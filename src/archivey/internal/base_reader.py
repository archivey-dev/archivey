"""The reader core every format backend sits on: ``ReadBackend`` and ``BaseArchiveReader``.

``open_archive`` picks a :class:`ReadBackend` from the registry (``registry.py``), and
the backend's ``open_read`` builds a reader: a :class:`BaseArchiveReader` subclass for
one format. The reader subclass supplies four hooks: list the members
(``_iter_members``), open one member's data (``_open_member``), describe the archive
(``_get_archive_info``) and release what it built (``_close_archive``). The base class
turns those into the public :class:`~archivey.ArchiveReader` surface and owns everything
that does not depend on the format: who may call when, the member list, links, limits,
verification and diagnostics. The class docstring of :class:`BaseArchiveReader` is the
full contract.

How a call flows. ``members()``, ``get()`` and ``open()`` first build the member list
once (``_materialize_members``). The list comes from the reader's single *member walk*
over ``_iter_members()`` (``_pull_member``): each member is registered and checked as
it is pulled (``_register_member``), and once the walk ends its links are resolved and
the list is published (``_finalize_and_publish``). ``open()`` then opens the member,
following links (``_open_with_link_follow``), and hands back an ``ArchiveStream`` that
translates errors, verifies checksums and is held to the decompression-ratio limit.
``stream_members()`` reads members and their data in one forward pass instead
(``_iter_with_data``), over the same walk. ``extract_all()`` hands the work to
``ExtractionCoordinator`` (``extraction.py``), which reads through such a pass or
through ``open()``. ``verify_all()`` reads the members' data to check it, skipping
members already proved. ``close()`` marks the reader closed and returns: calls in
progress stop at their next checkpoint, the member streams still open are closed, and
the backend is torn down by the last call out, once nothing reads through it.

``ReaderState`` (``reader_state.py``) decides whether a call may start and who runs
teardown.

Map of this file, in order:

- Module constants and helpers, :class:`ReadBackend` (the backend factory, and the
  magic, extension and capability tables detection and ``open_archive`` read).
- :class:`BaseArchiveReader`: the contract docstring, its class flags and
  ``__init__`` (its state grouped by the sections below), then sections marked
  ``# --- … ---``:

  - Backend contract: the abstract hooks, and the optional ``_translate_exception``.
  - Backend helpers: error translation and the shared-handle lock.
  - Live member streams and teardown.
  - Data passes: the ``(member, stream)`` pairs behind ``stream_members()``.
  - Decompression-ratio limits; measurement counters (and ``io_stats``); building
    member streams.
  - Publishing the listing; the member walk; registering each member and its
    presentation checks; member diagnostics that backends emit.
  - Link targets stored as member data; the name index and link resolution; a
    streaming reader's single forward pass.
  - The public API: archive-level facts.
  - Compressed sources: sizes and the outer codec stream.
  - The public API: listing, ``open()``/``read()``, ``verify_all()``,
    ``stream_members()``, ``extract_all()``, ``close()``.
  - Open-time validation and error stamping.

- Private helpers the reader uses: ``_ProgressivePassIterator`` (one cursor over the
  walk), ``_TranslatedErrorBoundary`` and ``_InternalMemberOpens``.
"""

from __future__ import annotations

import contextlib
import functools
import io
import logging
import math
import sys
import threading
import uuid
import weakref
from abc import ABC, abstractmethod
from bisect import bisect_left, bisect_right
from collections.abc import (
    Callable,
    Generator,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
    Set as AbstractSet,
)
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    BinaryIO,
    ClassVar,
    Literal,
    NamedTuple,
    NoReturn,
    Self,
    TypeAlias,
    TypeVar,
    cast,
    overload,
)
from weakref import WeakMethod, ref

from archivey.internal.caller_stop import (
    CallerStop,
    ProviderStop,
    as_raised_to_caller,
    combined,
    raise_collected,
)
from archivey.internal.overrides import override
from archivey.internal.pe_resources import ProgramResources

if TYPE_CHECKING:
    from archivey.config import PasswordInput
    from archivey.diagnostics import OnDiagnostic
    from archivey.internal.bomb_tracker import DecodeRatioGuard, ReadRatioTally
    from archivey.internal.config import StreamConfig
    from archivey.internal.password import _PasswordCandidates
    from archivey.internal.registry import ContentProbe
    from archivey.internal.streams.streamtools import HandleLock
    from archivey.types import OnSourceRead

from archivey.config import (
    DEFAULT_ARCHIVEY_CONFIG,
    ArchiveyConfig,
    DecoderLimits,
    ExtractionLimits,
    PartialDataRecovery,
    ProcessIsolation,
    SalvageLimits,
)
from archivey.cost import CostReceipt
from archivey.detection import FormatInfo
from archivey.diagnostics import (
    DiagnosticCode,
    DiagnosticSummary,
    DigestContext,
    DirectoryDataContext,
    EmptyArchiveContext,
    EncryptedVerificationContext,
    ExtractionReport,
    MemberListReport,
    MemberTimestampContext,
    NameDuplicateContext,
    NameEncodingContext,
    ReaderDisagreementContext,
    SolidReopenContext,
    SpecialFileDataContext,
    SymlinkTargetContext,
    UnconfirmedFormatContext,
    VerifyReport,
    raw_name_to_base64,
)
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticRaisedError,
    EncryptionError,
    FilterRejectionError,
    LinkTargetNotFoundError,
    LinkTargetNotFoundReason,
    PackageNotInstalledError,
    ReadError,
    ResourceLimitError,
    ResourceUnavailableError,
    TruncatedError,
    UnsupportedFeatureError,
    _UsageTypeError,
    _UsageValueError,
    exception_detail,
    raw_message_of,
)
from archivey.internal.arg_checks import (
    check_bool,
    check_byte_cap,
    check_callable,
    check_dest,
    check_extraction_limits,
    check_path_not_empty,
    describe_value,
)
from archivey.internal.cpus import usable_cpus
from archivey.internal.diagnostics_collector import (
    DiagnosticCollector,
    DiagnosticScope,
    EmitLog,
    collector_from_config,
    joined_summaries,
    leave_scope,
)
from archivey.internal.enum_args import coerce_enum
from archivey.internal.file_copy_pass import DEFAULT_FILE_COPY_PASS, FileCopyPass
from archivey.internal.format_provenance import (
    FormatProvenance,
    stamp_error_context,
    unconfirmed_context,
)
from archivey.internal.listing_limits import (
    ListingDecodeCount,
    ListingLimitTracker,
    StageDraws,
)
from archivey.internal.logs import backends as logger, integrity as integrity_logger
from archivey.internal.measurement import (
    ByteCounter,
    IoStats,
    SeekCounter,
    measurement_enabled,
)
from archivey.internal.member_pass import MemberPassImpl
from archivey.internal.naming import (
    emit_link_target_controls,
    emit_member_name_controls,
    link_target_name_keys,
    name_controls_possible,
    normalize_hardlink_target,
    resolve_link_target_name,
)
from archivey.internal.nesting import (
    NestAccount,
    NestDraws,
    enclosing_reader,
    take_joining_parent,
)
from archivey.internal.open_site import OpenSite
from archivey.internal.password import is_unverified_data_error
from archivey.internal.password_confirm import UnverifiedPasswordReadWatch
from archivey.internal.reader_state import (
    LifecycleState,
    LiveStreamReservation,
    OperationToken,
    PassKind,
    ReaderState,
    closed_reader_error,
    is_closed_reader_error,
)
from archivey.internal.remote import source_change
from archivey.internal.resource_usage import ResourceUsage, ResourceUsageRecorder
from archivey.internal.salvage import (
    QuietSalvageState,
    SalvageState,
    emit_salvage_unavailable,
    take_salvage_request,
)
from archivey.internal.selection import (
    CollectionSelector,
    normalize_member_selector,
)
from archivey.internal.sfx import HitValidator
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    ErrorStamp,
    ExceptionTranslator,
    MemberStreamParts,
    RewindWarning,
    _Opened,
    as_closed_source_error,
    compose_translators,
)
from archivey.internal.streams.callers_source import (
    from_source_callback,
    from_source_read,
)
from archivey.internal.streams.counting import (
    CountingReader,
    OutputCountingStream,
    SeekCountingStream,
)
from archivey.internal.streams.decompressor_stream import StreamChecksumError
from archivey.internal.streams.kept_errors import (
    KeptError,
    copy_to_raise,
    drop_frames,
    without_frames,
)
from archivey.internal.streams.readahead import ReadAheadStream
from archivey.internal.streams.small_member_stream import (
    SmallMemberOpenError,
    SmallMemberStream,
)
from archivey.internal.streams.streamtools import (
    OneReadEachStream,
    OverReadError,
    ReadableStream,
    is_seekable,
    read_exact,
    source_byte_size,
)
from archivey.internal.streams.streamtools.binaryio import ask_resume_offset
from archivey.internal.streams.streamtools.slice import SharedView
from archivey.internal.streams.verification import (
    SpanningCheckError,
    ask_verification_proofs,
    drop_spanning_ceiling,
    raise_member_level,
)
from archivey.internal.streams.verify import CustomDigests
from archivey.internal.timestamps import TimestampIssue
from archivey.internal.windows_reparse import (
    REPARSE_HEADER_BYTES,
    parse_reparse_data,
    reparse_payload_length,
)
from archivey.reader import ArchiveReader, MemberPass
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_IS_FILE_COPY,
    EXTRA_IS_JUNCTION,
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveFormat,
    ArchiveInfo,
    ArchiveMember,
    BackendUse,
    CompressionAlgorithm,
    ContainerFormat,
    ExtractionPolicy,
    ExtractionPolicyStr,
    ExtractionProgress,
    ExtractionStatus,
    HashAlgorithm,
    MagicSignature,
    MemberFilter,
    MemberSelectorArg,
    MemberStreams,
    MemberType,
    MissingComponent,
    OnProblem,
    OnProblemStr,
    OptionalLibrary,
    OverwritePolicy,
    OverwritePolicyStr,
    StreamFormat,
    TrailerSignature,
    Verification,
)

UNREADABLE_LINK_TARGET_ERRORS: tuple[type[ArchiveyError], ...] = (
    CorruptionError,
    UnsupportedFeatureError,
    PackageNotInstalledError,
    ResourceUnavailableError,
)
"""What a read of one link's data-stored target may raise without failing the listing.

Damage (``CorruptionError``, and ``TruncatedError`` under it), a method or variant this
reader does not decode (``UnsupportedFeatureError``), and an optional library the
member's data needs that is not installed (``PackageNotInstalledError``: a codec, or
``cryptography`` for WinZip AES) are each about that one member's data. A system that
did not give a resource for the read (``ResourceUnavailableError``: no descriptor,
memory or process slot to start ``unrar``) says nothing about the archive, so it does
not fail the listing either. ``ReadError`` for a command line that is too long cannot
happen here: a link is read through a placeholder, or through a plain name no longer
than ``rar.unrar.unrar_plain_name_max``, which keeps the mask within argv limits.
Listing and a data pass leave the link targetless and report it
(``_report_unreadable_link_target``); opening or extracting the link reads it again and
raises the error itself. ``EncryptionError`` is not here: the backends catch it where
they read and report it with its own reason.
"""

_CAPPED_READ_CHUNK = 1 << 20
"""How much one step of ``read(max_bytes=)`` asks a member stream for, so that a large
cap does not make a decoder allocate a buffer of that size."""

MAX_LINK_TARGET_BYTES = 4096
"""Longest symlink target, in stored bytes, that a reader accepts from member data.

ZIP, 7z and RAR4 store a symlink's target as the member's *data*, which can be
compressed, so without a bound a few hundred KiB of archive decode to gigabytes inside
``members()``. A target is a path: ``PATH_MAX`` is 4096 on Linux and 1024 on macOS, so
no symlink a POSIX system wrote is longer. A longer one is treated as corrupt or
malicious — left unset with a ``SYMLINK_TARGET_UNAVAILABLE`` diagnostic, never
truncated, since a shortened path would point somewhere the archive did not say.

On Windows the number is a policy, not a consequence of ``PATH_MAX``: an extended-length
path runs to 32 767 UTF-16 units, so a genuine Windows symlink could carry a longer
target, and the same cap applied to a reparse buffer's target refuses it. That is
deliberate. The maintainer's ruling is about target length whatever format carries it —
a target over 4096 bytes is rejected as corrupt or malicious — so it is not a bug on
Windows input.

Targets stored in a header (TAR's ``linkname``, RAR5's redirection record, Rock Ridge)
are not read through this cap: the header parser has already allocated them, and
``ListingLimits.max_metadata_bytes`` weighs them at registration.
"""


# Members ``_drain_walk`` pulls per hold of the walk lock: enough that the lock and
# guards cost nothing per member, few enough that a pass on another thread is not kept
# waiting for a whole listing.
_DRAIN_BATCH = 256

# The limits a reader with salvage off holds: one frozen instance, never read.
_UNUSED_SALVAGE_LIMITS = SalvageLimits()


# The read size verify_all() uses to read a member again for a spanning check.
_VERIFY_ALL_CHUNK = 1 << 20

# The reader whose ``open_nested`` is opening its member on this thread now: that
# open sees seeking as declared (``_seek_declared``).
_SEEK_FOR_NESTED: ContextVar[BaseArchiveReader | None] = ContextVar(
    "archivey_seek_for_nested", default=None
)


def _closer_of(source: Iterator[object]) -> Callable[[], None] | None:
    """The ``close`` of a backend's pass iterator when it is a generator, else ``None``.

    Recorded as the pass token's ``pass_closer`` so that ``close()`` can wind the
    backend pass down before teardown when the caller's iterator is suspended at a yield.
    """
    return source.close if isinstance(source, Generator) else None


def _apply_last_entry_wins_is_current(members: list[ArchiveMember]) -> None:
    """Stamp is_current for duplicate names (last same-name entry wins).

    A member the backend already marked not current (a RAR ``path;N`` file-version
    history row, an older plain ISO 9660 version) keeps that flag and takes no part
    in the count: a superseded version stays superseded even when a crafted archive
    repeats it. Members whose ``name`` appears only once among the rest are left
    unchanged.
    """
    current_names = [member.name for member in members if member.is_current]
    if len(set(current_names)) == len(current_names):
        # No duplicate names, the common case: nothing to stamp.
        return
    counts: dict[str, int] = {}
    for name in current_names:
        counts[name] = counts.get(name, 0) + 1

    seen: set[str] = set()
    for member in reversed(members):
        if counts.get(member.name, 0) < 2 or not member.is_current:
            continue
        if member.name in seen:
            member.is_current = False
            member._superseded_by_name = True
        else:
            member.is_current = True
            seen.add(member.name)


def _settle_listing(members: list[ArchiveMember]) -> None:
    """The listing that holds ``members`` is complete: the walk will not update them
    again (``member_state_final``).

    Only for a listing that completed. A walk that stopped (a pass left early, a
    failure, the reader closing) leaves the flag set: what it would have learned is
    still unknown. The member's other reasons to wait (an unread link target, an
    unread size) are cleared only by the read that resolves them.
    """
    for member in members:
        member._listing_pending = False


def _raise_first_problem(report: ExtractionReport, archive_name: str | None) -> None:
    """Raise once an ``OnProblem.FINISH`` extraction ended with a problem.

    The first problem in member order decides the error: a refusal raises the same
    :class:`FilterRejectionError` as ``_raise_if_blocked``, and a failure raises that
    member's own error. Either way the error's ``report`` is the whole report.
    """
    for result in report.results:
        if result.status is ExtractionStatus.BLOCKED:
            _raise_if_blocked(report, archive_name)
        if result.status is ExtractionStatus.FAILED and result.error is not None:
            # An OSError has no declared ``report``; it takes the attribute as an
            # ArchiveyError does, so one ``except`` clause reads both the same way.
            # An exception that refuses it (slots, a read-only property of its own)
            # is raised as it is, without the report.
            with contextlib.suppress(AttributeError, TypeError):
                setattr(result.error, "report", report)  # noqa: B010
            raise result.error


def _raise_if_blocked(report: ExtractionReport, archive_name: str | None) -> None:
    """Raise once an extraction ended with refused members.

    The error names the first refused member and carries the whole report, so a
    caller that catches it loses nothing a returned report would have told it. The
    first refusal's own error is its ``__cause__``.
    """
    blocked = [r for r in report.results if r.status is ExtractionStatus.BLOCKED]
    if not blocked:
        return
    first = blocked[0]
    reason = raw_message_of(first.error) if first.error is not None else "refused"
    count = len(blocked)
    refused = (
        "Extraction refused this member and did not write it"
        if count == 1
        else f"Extraction refused this member and {count - 1} more, and wrote none of them"
    )
    error = FilterRejectionError(
        f"{refused}. The error's report holds what happened to every other member. "
        f"First refusal: {reason}",
        archive_name=archive_name,
        member_name=first.member.name,
        report=report,
    )
    raise error from first.error


class SolidRun(NamedTuple):
    """Where an ``open()`` starts decoding: :meth:`BaseArchiveReader._solid_run`.

    ``key`` names the run (a 7z folder, a solid RAR archive). ``offset`` is the member's
    first byte in the run's decoded output, ``size`` its length. ``start`` is where this
    open's decode begins: 0, the run's start, unless the backend goes on from where an
    earlier open left its decoder, or starts at a restart point. ``reports_stop``: the
    backend calls :meth:`BaseArchiveReader._solid_open_stopped` when the open's stream
    closes, with how far it decoded.
    """

    key: Hashable
    offset: int
    size: int
    start: int = 0
    reports_stop: bool = False


class _Ranges:
    """A set of offsets, as sorted and disjoint ranges."""

    __slots__ = ("_starts", "_stops")

    def __init__(self) -> None:
        self._starts: list[int] = []
        self._stops: list[int] = []

    def add(self, start: int, stop: int) -> None:
        if start >= stop:
            return
        # The ranges that touch the new one, which joins them.
        first = bisect_left(self._stops, start)
        last = bisect_right(self._starts, stop)
        if first < last:
            start = min(start, self._starts[first])
            stop = max(stop, self._stops[last - 1])
        self._starts[first:last] = [start]
        self._stops[first:last] = [stop]

    def _inside(self, start: int, stop: int) -> Iterator[tuple[int, int]]:
        """The ranges cut to ``start`` to ``stop``, in order."""
        for i in range(bisect_right(self._stops, start), len(self._starts)):
            if self._starts[i] >= stop:
                return
            yield max(start, self._starts[i]), min(stop, self._stops[i])

    def count(
        self, start: int, stop: int, others: Iterable[tuple[int, int]] = ()
    ) -> int:
        """How many offsets in ``start`` to ``stop`` are in the set or in ``others``."""
        ranges = list(self._inside(start, stop))
        ranges += [(max(start, low), min(stop, high)) for low, high in others]
        total, at = 0, start
        for low, high in sorted(ranges):
            total += max(0, high - max(low, at))
            at = max(at, high)
        return total


class _SolidDecoded:
    """What opens have decoded of one solid run, and of that what they decoded only to
    skip. An open can start past bytes no open has decoded (a restart point in a 7z
    folder), so both are ranges."""

    __slots__ = ("decoded", "skipped")

    def __init__(self) -> None:
        self.decoded = _Ranges()
        self.skipped = _Ranges()

    def add(self, run: SolidRun) -> None:
        """Record an open that has decoded ``run``."""
        self.decoded.add(run.start, run.offset + run.size)
        self.skipped.add(run.start, run.offset)

    def bytes_again(
        self,
        run: SolidRun,
        others: Iterable[SolidRun] = (),
        claims: Iterable[tuple[int, int]] = (),
    ) -> int:
        """How many of the bytes ``run`` would decode were decoded before, counting
        ``others`` and the ranges ``claims`` as decoded too. The member's own count only
        where they were skipped: a read of the same member again pays for them in an
        archive that is not solid too."""
        others = tuple(others)
        decoded = [(other.start, other.offset + other.size) for other in others]
        prefix = self.decoded.count(run.start, run.offset, [*decoded, *claims])
        skipped = [(other.start, other.offset) for other in others]
        return prefix + self.skipped.count(run.offset, run.offset + run.size, skipped)


@dataclass(frozen=True)
class _Materialized:
    """The published member listing: the report, frozen when the walk is published.

    Setting ``BaseArchiveReader._materialized`` to one of these is the single atomic
    point at which a listing becomes visible to other threads and later calls. Name
    lookups read the walk's own index, ``BaseArchiveReader._listed_by_name``.
    """

    report: MemberListReport


_T = TypeVar("_T")

# The key of the mark on a reader's listing error and its copies, in the exception's
# ``__dict__``, which a copy keeps: the archive id of the reader whose listing it ended
# (``BaseArchiveReader._is_listing_error``).
_LISTING_ERROR_OF = "_archivey_listing_error_of"

# Stream formats that carry, or can carry, a checksum over the whole decoded stream
# or its last block, which is checked only when the stream's end is read. A read that
# stops before that end leaves the checksum unchecked, and says so: TAR's trailing scan
# at its bound, and a by-name lookup in a listing that ended on damage
# (``BaseArchiveReader._found_in_damaged_listing``).
STREAMS_WITH_CHECKSUM = frozenset(
    (
        StreamFormat.GZIP,
        StreamFormat.BZIP2,
        StreamFormat.XZ,
        StreamFormat.ZSTD,
        StreamFormat("lz4"),
        StreamFormat.LZIP,
        StreamFormat.ZLIB,
    )
)

# The ``_record_once`` key of the report a by-name lookup makes in a damaged listing
# (``BaseArchiveReader._judge_found_by_name``): this, less the position of the stream it
# reports. Member ids start at 0.
_FOUND_IN_DAMAGE_KEY = -1


def _data_owner(member: ArchiveMember) -> ArchiveMember:
    """The member whose data a read of ``member`` decodes, for the per-member ratio:
    a RAR file copy's source (a copy is a ``FILE``, so the link follow does not reach
    it, and it stores no data of its own), else ``member``."""
    copied = member.link_target_member
    if copied is not None and member.extra.get(EXTRA_IS_FILE_COPY):
        return copied
    return member


def _new_read_ratio_tally() -> ReadRatioTally:
    # Imported here: the codec layer imports reader-side modules at load.
    from archivey.internal.bomb_tracker import ReadRatioTally

    return ReadRatioTally()


def pass_has_data(member: ArchiveMember) -> bool:
    """Whether a data pass yields a stream for ``member``: the members ``open()`` reads.

    A ``FILE``, and a ``DIRECTORY`` whose header declares data (a non-zero ``size``):
    the bytes ``MEMBER_DATA_IGNORED`` reports and extraction does not write
    (DR-25). Every other member has no data of its own, so the pass yields ``None``.
    ``open()`` applies the same test to the member a link resolves to, so a pass and
    a random-access read deliver the same bytes and refuse the same members, except
    a bit-3 ZIP directory read from a source that cannot seek: its size arrives after
    its data, so ``size`` is ``None`` when the pass reaches it and the pass yields
    ``None`` where ``open()`` from a seekable source reads.
    """
    if member.is_file:
        return True
    return member.type is MemberType.DIRECTORY and bool(member.size)


def reject_start_offset(
    start_offset: int,
    fmt: ArchiveFormat,
    archive_name: str | None,
    end_offset: int | None = None,
    program_resources: ProgramResources | None = None,
) -> None:
    """Refuse a nonzero ``open_read(start_offset=…)``, or any ``end_offset`` or
    ``program_resources``, for a format that cannot honour it.

    Only the self-extracting formats (RAR / 7z / ZIP / LHA / ARJ) are ever handed a nonzero
    offset behind an executable stub, and a compressed TAR or single-file stream behind
    a ``#!`` script (:func:`open_at_script_payload`), because only those are scanned for
    by ``detect_format``. Reaching here with an offset means a caller invented one, and
    reading from byte 0 instead would answer with the wrong bytes rather than say so.
    """
    if start_offset:
        raise UnsupportedFeatureError(
            f"{fmt.display_name} cannot be opened at a nonzero start offset "
            f"({start_offset}): the format carries no self-extracting stub.",
            source_format=fmt,
            archive_name=archive_name,
        )
    if end_offset is not None:
        raise UnsupportedFeatureError(
            f"{fmt.display_name} cannot be opened with an end offset "
            f"({end_offset}): the format carries no self-extracting stub.",
            source_format=fmt,
            archive_name=archive_name,
        )
    if program_resources is not None:
        raise UnsupportedFeatureError(
            f"{fmt.display_name} cannot be opened with a program's resources: the "
            "format carries no self-extracting stub.",
            source_format=fmt,
            archive_name=archive_name,
        )


def open_at_script_payload(
    source: ArchiveSource,
    start_offset: int,
    fmt: ArchiveFormat,
    archive_name: str | None,
    end_offset: int | None = None,
    program_resources: ProgramResources | None = None,
) -> None:
    """Move ``source`` to a compressed stream that starts ``start_offset`` bytes in,
    behind a ``#!`` script, so the reader sees that byte as its first.

    Detection hands a compressed TAR or a single-file stream a start offset only when
    it found the stream behind a script launcher (a CPack ``.sh`` installer, a
    hand-rolled one). A script ends where the stream starts, so an ``end_offset`` or
    a program's resources, which only an executable stub has, are refused as for any
    format without a stub, and so is any offset for an uncompressed TAR, which the
    scan never claims there. On a seekable source the offset becomes the source's
    offset 0 (:meth:`ArchiveSource.start_at`); on a pipe the script's bytes are read
    and dropped. Either way :attr:`ArchiveSource.payload_origin` keeps the offset, which
    the reader's codec adds to the offsets its messages name.
    """
    # Detection claims only a compressed stream behind a script. An uncompressed TAR
    # would also name its header offsets from the payload, not the file.
    uncompressed = fmt.stream is StreamFormat.UNCOMPRESSED
    reject_start_offset(
        start_offset if uncompressed else 0,
        fmt,
        archive_name,
        end_offset,
        program_resources,
    )
    if not start_offset:
        return
    source.payload_origin = start_offset
    if source.seekable():
        source.start_at(start_offset)
        return
    left = start_offset
    while left:
        chunk = source.read(min(left, 1 << 16))
        if not chunk:
            raise TruncatedError(
                f"The source ends {left} bytes before the {fmt.display_name} stream "
                f"it should hold at offset {start_offset}",
                source_format=fmt,
                archive_name=archive_name,
            )
        left -= len(chunk)


RefinementCheck: TypeAlias = Callable[..., bool]
"""``check(peek, name, inflate=...)`` of :attr:`ReadBackend.MAGIC_REFINEMENTS`:
``inflate`` decodes a deflate block where the caller's ``process_isolation`` says."""


class ReadBackend(ABC):
    """Stateless factory for creating ArchiveReader instances.

    Each backend declares its magic and extensions **as data**, and every entry names
    the :class:`ArchiveFormat` it implies, so a *multi-format* backend (the single
    ``SingleFileBackend``, the TAR backend over ``TAR`` + its compressed combos) can map
    each signal to the right format. The detector aggregates these across all registered
    backends; backends carry no ``detect()`` method.
    """

    FORMATS: tuple[ArchiveFormat, ...]
    # Whether the backend also reads each of its ``FORMATS`` inside every single-file
    # compression stream: TAR's ``.tar.gz``, CPIO's ``.cpio.gz``. The
    # registry makes those pairs when asked, from the codecs registered then, so a
    # codec registered later reaches them too; ``FORMATS`` does not list them.
    STREAM_PAIRS: ClassVar[bool] = False
    # The extensions a stream's own is appended to for those pairs: ``.tar`` gives
    # ``.tar.gz``, ``.tar.xz``, and so on. Each must also be an ``EXTENSIONS`` key,
    # which names the container. Other pair spellings (``.tgz``) go in ``EXTENSIONS``.
    PAIR_EXTENSIONS: ClassVar[tuple[str, ...]] = ()
    # Whether this is the backend for a single compressed file, with no container:
    # ``ArchiveFormat(RAW_STREAM, <stream>)`` for every single-file codec, made when
    # asked like the pairs above. Only ``SingleFileBackend`` sets it.
    RAW_STREAMS: ClassVar[bool] = False
    # ".gz" -> ArchiveFormat.GZ
    EXTENSIONS: Mapping[str, ArchiveFormat] = {}
    # Exact magic-byte signals as data (offset, bytes, format), accepted on the byte match.
    MAGIC: tuple[MagicSignature, ...] = ()
    # Magic the inner-container probe looks for in the first 512 decoded bytes of a
    # single-file compressed stream, naming the uncompressed container it finds there:
    # TAR's ``ustar`` makes a ``.gz`` a ``TAR_GZ``, and a sequential plugin's magic makes
    # one ``(<plugin container>, GZIP)``. Only a backend that reads that container
    # through every single-file codec declares it.
    INNER_MAGIC: tuple[MagicSignature, ...] = ()
    # Magic to hunt for *behind an executable stub*, for the formats that ship as
    # self-extracting archives (RAR / 7z / ZIP / LHA / ARJ). The offset is where the magic
    # sits in the *payload* (0, or 2 for LHA's method id), wherever in the file the
    # payload starts; the
    # detector searches for them within the shared SFX_MAX window when the leading
    # bytes look executable-shaped, and reports the match position as
    # ``FormatInfo.payload_offset``. Deliberately a separate, narrower table than
    # ``MAGIC``: ZIP declares only its local-file header here, because scanning a stub
    # for the EOCD or spanned markers would claim any file containing those four bytes.
    SFX_MAGIC: tuple[MagicSignature, ...] = ()
    # Format-owned check the SFX scan calls on a candidate-relative view plus
    # known remaining length from that origin (``None`` if the source size is
    # unknown). ``None`` here means "needle match is enough". ZIP, 7z, and RAR
    # all supply one so a stub that merely contains their magic bytes is not
    # claimed: ZIP's local-header sanity check, 7z ``StartHeaderCRC``, RAR 5
    # main-header CRC32 / RAR 4 MAIN.
    # Returns :class:`~archivey.internal.sfx.HitOutcome`; the detector treats
    # anything other than ``VALID`` as "skip and continue".
    # Subclasses that supply a function must wrap it in ``staticmethod`` — a bare
    # function on the class body is a descriptor, and an instance lookup would bind
    # ``self`` as the first argument. The other detection tables (MAGIC, SFX_MAGIC)
    # are inert data and do not have this problem.
    SFX_HIT_VALIDATOR: ClassVar[HitValidator | None] = None
    # Whether this backend's parser finds a payload behind a stub with its own capped
    # forward scan (``sfx.scan_for_magic``), as the RAR, 7z, LHA, ARJ and CAB parsers
    # do. The detector applies the same rejection cap to these formats only, so
    # detection gives up exactly where forced ``format=`` does. A format whose reader
    # locates its directory another way (ZIP reads the end of central directory from the
    # tail) has no scan to agree with and is never capped.
    SFX_PARSER_SCANS: ClassVar[bool] = False
    # Formats this backend reads that have no exact magic and are recognized by a content
    # probe instead: (format, probe) pairs, where the probe inspects a peeked prefix and
    # returns True on a match (Brotli has no signature; zlib's 2-byte header is too weak).
    CONTENT_PROBES: tuple[tuple[ArchiveFormat, ContentProbe], ...] = ()
    # Formats this backend reads whose first block checks itself, with no magic to find:
    # (format, check) pairs, where the check takes the peeked prefix and returns True
    # when it opens with such a block (a v7 TAR header, by its checksum). Stronger
    # evidence than a content probe, so it runs on every source, named or not.
    HEADER_CHECKS: tuple[tuple[ArchiveFormat, Callable[[bytes], bool]], ...] = ()
    # Exact magic at the start of a fixed-length block at EOF. A hit is ``magic`` /
    # ``CERTAIN``, and it outranks a near-magic format listed in ``preempts``.
    TRAILER: tuple[TrailerSignature, ...] = ()
    # A narrower reading of another format's exact magic: (format, check) pairs, where
    # ``format`` is the one whose magic matched and ``check(peek, name)`` says, from the
    # source's bytes and its name (or ``None``), that the file is this backend's format
    # instead (a XAR that is a macOS installer package). On a source that can seek,
    # ``peek(end)`` returns the source's first ``end`` bytes, within detection's read
    # ceiling; on a forward-only one it may return only what detection already holds
    # (the near window), so detection never waits on a pipe for it. The check keeps
    # its own read small and bounded, as it runs on every hit of that magic. ``None`` in
    # its place is a check whose package is missing: detection then goes by the name's
    # extension alone, as it does under a policy that bars the package.
    MAGIC_REFINEMENTS: tuple[tuple[ArchiveFormat, RefinementCheck | None], ...] = ()
    # False when the backend exists so detection can name the format, and open
    # refuses it. Availability is NONE with nothing to install.
    READ_IMPLEMENTED: bool = True
    # The ``UnsupportedFeatureError`` text when ``READ_IMPLEMENTED`` is false.
    UNSUPPORTED_MESSAGE: str | None = None
    # Whether open_pipe() may open a NON-SEEKABLE source: true for,
    # among others, TAR, ZIP (by its local headers) and the single-file codecs; false
    # for, among others, ISO and 7z. Each backend with it false says why in
    # NON_SEEKABLE_REASON. Random access (streaming=False) always requires a seekable
    # source (repeatable open()/read() cannot be honored over one forward pass, and
    # the library never implicitly buffers), so that side needs no per-backend flag.
    SUPPORTS_STREAMING_NON_SEEKABLE: bool = False
    # Why a format with the flag above False cannot come from a non-seekable source,
    # as a clause for open_archive()'s StreamNotSeekableError. A backend whose reason
    # differs from this default says its own (7z: its index is at the end).
    NON_SEEKABLE_REASON: str = "its index is not at the front of the stream"
    # Whether this backend's format has encryption a password could unlock. Checked
    # centrally by open_archive(): a password passed for a format that cannot use one is
    # accepted and recorded as PASSWORD_ARGUMENT_UNUSED (a keyring offered, not an
    # assertion about this archive). ZIP sets this True; the native 7z/RAR readers too.
    SUPPORTS_PASSWORD: bool = False
    # Whether this backend's reader has a salvage search
    # (``ArchiveyConfig(salvage=...)``, ``archivey.internal.salvage``). A reader asked
    # to salvage by a backend without one records SALVAGE_UNAVAILABLE at open and reads
    # as it does without salvage.
    SUPPORTS_SALVAGE: bool = False
    # Whether this backend applies the caller's fallback encoding when decoding member
    # names. False for backends that decode names some other way — 7z stores UTF-16LE,
    # the directory and single-file names come from the filesystem.
    USES_ENCODING: bool = False
    # The optional package this backend needs, an ``OptionalLibrary``; the registry
    # derives availability centrally from whether it imports. ``None`` for core
    # backends.
    OPTIONAL_DEPENDENCY: OptionalLibrary | None = None
    # More modules the backend imports, checked after ``OPTIONAL_DEPENDENCY`` the same
    # way. Only plugin backends set it (``FormatHandler.requires``); ``INSTALL_HINT``
    # covers them all.
    REQUIRED_MODULES: tuple[str, ...] = ()
    # Human-readable install hint surfaced when the dependency is absent
    # (e.g. "pip install archivey[recommended]").
    INSTALL_HINT: str | None = None
    # The distribution that has the reader, when this class only stands in for it: the
    # format is recognised and not read (``format_table.HINTED_FORMATS``).
    READS_FOR: str | None = None
    # Whether ``CONTENT_PROBES`` is archivey's own check of a format that a package
    # reads (``hint_checks``). It then runs on every install and under every provider
    # policy.
    CORE_PROBES: ClassVar[bool] = False
    # The installed package whose manifest the backend comes from, or None.
    PROVIDER: ClassVar[str | None] = None

    @classmethod
    def missing_programs(cls, config: ArchiveyConfig) -> tuple[MissingComponent, ...]:
        """External programs this backend can use that are not usable here.

        A backend that still opens and lists without them makes its format ``PARTIAL``
        in the public ``format_availability()`` query. Only that query calls this: a
        backend may run a program once to identify it, and ``open_archive`` must not
        pay for that. Empty for backends that run no external program. ``config`` is the
        one the query was passed, for a setting that names a program to run.
        """
        return ()

    @abstractmethod
    def open_read(
        self,
        source: ArchiveSource,
        format: ArchiveFormat,
        streaming: bool,
        passwords: _PasswordCandidates | None,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
        start_offset: int = 0,
        end_offset: int | None = None,
        program_resources: ProgramResources | None = None,
    ) -> BaseArchiveReader:
        """Open ``source`` as ``format`` (the resolved format the registry selected this
        backend for — either detected by ``open_archive`` or supplied by the caller).

        ``source`` is the :class:`ArchiveSource` the boundary built. The reader this
        returns owns it and closes it on teardown; a constructor that raises leaves it to
        ``open_archive``, which closes it. A
        multi-format backend uses it to pick its concrete codec/variant rather than
        re-inspecting the source.

        ``collector`` is the prospective reader's diagnostic collector (created before
        detection). When omitted, the reader creates one from ``config``.

        ``start_offset`` is where the archive proper begins inside ``source`` — nonzero
        only for a self-extracting archive behind an executable stub, where it carries
        detection's ``FormatInfo.payload_offset``. A backend that accepts it MUST behave
        exactly as if it had been handed a view of ``source`` starting at that offset:
        nothing before it belongs to the archive. (The one visible difference is that a
        backend may still use the original path for an external tool that finds the
        payload itself — ``unrar`` on an SFX file.) Backends whose formats never carry a
        stub reject a nonzero value rather than silently reading from byte 0.

        ``end_offset`` is where the archive's region ends, when a signed executable's
        certificate table follows it. Detection reads it from the executable's headers
        (``FormatInfo.payload_end``); under a forced ``format=``, ``open_archive``
        reads it from the same headers, so both open the same region. With it the
        promise is a view of ``[start_offset, end_offset)``: nothing at or past it is
        read, and it is not reported as data after the archive. A backend never looks
        for an end itself. Backends whose formats never carry a stub (no
        ``SFX_MAGIC``) are never passed one, and reject it.

        ``program_resources`` is where the resources of a PE program at the start of
        ``source`` sit, read lazily (:class:`~archivey.internal.pe_resources.\
ProgramResources`). ``open_archive`` passes one to every backend with ``SFX_MAGIC``
        on a seekable source of known size, detected or forced alike. A backend may
        consult it only to decide that a non-zero byte after its archive belongs to
        the program: the archive is stored as a resource, and the byte follows that
        resource. It never changes what the archive holds, and it is the one place a
        backend learns about bytes before ``start_offset``. Backends without
        ``SFX_MAGIC`` are never passed one, and reject it.
        """
        ...


def special_file_has_data_report(
    member: ArchiveMember,
) -> tuple[DiagnosticCode, str, SpecialFileDataContext]:
    """The ``MEMBER_SPECIAL_FILE_HAS_DATA`` report for a ``FILE`` whose stored type is
    a device, FIFO or socket (``extra["special_file_type"]`` is set): its code, message
    and context, without the archive name or member id."""
    special = member.extra.get(EXTRA_SPECIAL_FILE_TYPE)
    assert isinstance(special, str)
    size = member.size
    stored = "data" if size is None else f"{size} bytes"
    # "unknown" stands for file-type bits no Unix type uses; the four named
    # kinds read as nouns.
    kind = (
        "an unrecognized file type"
        if special == "unknown"
        else f"a {special.replace('_', ' ')}"
    )
    return (
        DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA,
        (
            f"Member {quoted(member.name)} is listed as a file: the archive marks it "
            f"as {kind} and stores {stored} for it."
        ),
        SpecialFileDataContext(
            member_name=member.name, special_file_type=special, size=size
        ),
    )


class ProviderAwareRLock:
    """A re-entrant lock whose wait first asks whether the caller is inside a password
    provider call its holder's thread runs (``ReaderState.refuse_wait_on_provider``).

    A provider runs on the thread of the operation that needs the password, which may
    hold this lock (listing finalization reading a link target). A helper the provider
    hands work to in its own context would otherwise wait for that operation forever.
    """

    __slots__ = ("_depth", "_lock", "_owner", "_state")

    def __init__(self, state: ReaderState) -> None:
        self._lock = threading.RLock()
        self._state = state
        self._owner: int | None = None
        self._depth = 0

    def __enter__(self) -> Self:
        if not self._lock.acquire(blocking=False):
            self._state.refuse_wait_on_provider(self._owner)
            self._lock.acquire()
        self._owner = threading.get_ident()
        self._depth += 1
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._depth -= 1
        if not self._depth:
            self._owner = None
        self._lock.release()


def _member_decodes(member: ArchiveMember) -> bool:
    """Whether reading ``member`` decodes: it is encrypted, or its listed compression
    has a method other than ``STORED``. A member of a compressed TAR is listed
    ``STORED``: the archive stream it is a slice of is decoded, which
    :func:`_seek_back_decodes` tells."""
    return member.is_encrypted or any(
        method.algo is not CompressionAlgorithm.STORED for method in member.compression
    )


def _seek_back_decodes(stream: object) -> bool:
    """Whether a seek to byte 1 of the member ``stream`` reads restarts before it: a
    decoder under it, the member's own or the archive stream a member of a
    compressed TAR is a slice of, decodes the way there again. A slice of a seekable
    source answers 1; a stream that cannot answer counts as one. Bytes a layer below
    keeps count as served without decoding (``counting_kept``): a stored member of
    an archive read through ``open_nested`` keeps nothing of its own."""
    from archivey.internal.streams.kept_ranges import counting_kept

    with counting_kept():
        resume = ask_resume_offset(stream, 1)
    return resume is not None and resume < 1


class BaseArchiveReader(ArchiveReader):
    """Internal helper base for all format readers — the backend contract lives here.

    Implements the public :class:`ArchiveReader` surface (iteration, lookup, link
    following, lifecycle). Format backends extend **this**, not ``ArchiveReader``.

    Implementing a backend
    ----------------------
    **MUST implement** (abstract):

    - ``_iter_members()``       — yield every :class:`ArchiveMember` once, in archive
      order.
    - ``_open_member(member)``  — open a ``FILE`` member's data and return it as
      ``_member_parts(raw, ...)``. One ``ArchiveStream`` then serves it (every member
      handle the library hands out is one: uniform error translation/stamping, the
      ``size`` advertisement, and room to grow shared handle features).
    - ``_get_archive_info()``   — return the :class:`ArchiveInfo` (format, solidity,
      cost, …).
    - ``_close_archive()``      — release what the backend built (called once, at
      teardown; see its docstring).

    **MUST set** when it differs from the default (``True``):

    - ``_MEMBER_LIST_UPFRONT``    — does the backend have a true upfront index (central
      directory, 7z header, or a header walk already done at open, as RAR's) that yields
      the full member list *without a further scan*? This is the predicate behind
      :meth:`members_report_if_available` (it returns a report when ``True``, else
      ``None``). It does **not** gate the access-mode-enforced methods — those key off
      the ``streaming`` flag alone.

    Access-mode enforcement (independent of the flag above): a ``streaming=True`` reader
    is forward-only, so ``members``/``get``/``open``/``read`` all raise
    ``ArchiveyUsageError`` — uniformly, not per-backend. Only a single pass of
    ``__iter__``/``stream_members``/``extract_all`` is allowed; ``members_report()`` may
    finish or return that pass. ``members_report_if_available()`` is a scan-free,
    index-only peek. ``member in reader`` is identity-based and scan-free, so it works in
    either mode; there is no ``__len__``/``__getitem__`` (name lookup is ``get()``).

    **MAY override**:

    - ``_solid_run(member)`` — where ``open()`` starts decoding for ``member``, for a
      backend whose every open decodes a shared run from its start. Feeds the
      once-per-reader re-decode record; the default (``None``) never logs.
    - ``_pass_member_stream(member)`` — the stream a data pass yields for a member
      with data. Lazy by default. A backend may serve the member from a resource its
      own ``_iter_with_data`` sets up for the pass before it delegates to the default
      (RAR's nonsolid batches).
    - ``_iter_with_data()`` — see its own docstring. The default serves both access
      modes; a backend whose members share one decoder or process across the pass
      (7z, solid RAR) overrides it, because the pass owns that decoder. Overrides
      **MUST** route their forward metadata pass through the shared
      instance-held progressive pass (``_begin_forward_pass``) so
      ``members_report()`` can finish an interrupted pass and the resolved cache is
      finalized on completion. A backend whose own pass walks a cached list (7z, solid
      RAR) iterates ``_listed_members()``, which does that in streaming and drains the
      shared walk in random access, so its members are the reader's own objects.
    - Narrower hooks, each documented where it is defined: ``_translate_exception``
      (map the backend library's errors), ``_ensure_link_target`` (read a symlink
      target stored as member data, with ``_LINK_TARGETS_IN_DATA``),
      ``_pass_reads_through_walk`` with ``_open_member_in_walk`` (a random-access
      pass that reads data through the walk, as TAR's does),
      ``_member_data_is_stream_bytes`` (ratio limits), ``_archive_comment`` and
      ``_cost_receipt`` (answer without a pass over the index),
      ``_prepare_link_target_reads``, ``_awaiting_spanning_checks``,
      ``_listed_in_index_order``, ``_validate_at_open`` and
      ``_check_extraction_dest``.

    Everything else here (``_materialize_members``, ``_resolve_link``,
    ``_open_with_link_follow``, ``_stamp_error_context``) is internal plumbing and is not
    an extension point.
    """

    # Is the full member list available without reading member data (e.g. a central
    # directory)? Drives members_report_if_available(); does not gate the streaming methods.
    _MEMBER_LIST_UPFRONT: bool = True
    # Can a symlink's target be stored as member data, read by ``_ensure_link_target``
    # (ZIP, 7z, RAR 4)? Such a link reads ``member_state_final=False`` until that read.
    # Elsewhere the target is set while the member is typed, so nothing is left to read.
    _LINK_TARGETS_IN_DATA: bool = False
    #: Whether the reader's passes use :meth:`_decode_ahead_threads`.
    _DECODES_AHEAD: bool = False
    # Is a member's name final when the walk registers it? A ZIP read from a pipe
    # renames members from the central directory at the end; it reports duplicate
    # names then (``_emit_name_duplicates``), not at registration.
    _NAMES_FINAL_AT_REGISTRATION: bool = True
    # Does a forward pass change members it has already yielded, once the walk ends (a
    # ZIP read from a pipe, whose central directory comes last)? ``extract_all`` then
    # stages each such member's data and places the members only once the walk has
    # ended (``ExtractionCoordinator._stage_then_place``).
    _REVISES_YIELDED_MEMBERS: bool = False
    # How deep inside other archives this reader reads (``ReaderContext.open_nested``):
    # 0 for the archive the caller opened. Above 0, the outer listing checks the names.
    _nested_depth: int = 0

    def __init__(
        self,
        format: ArchiveFormat,
        streaming: bool,
        archive_name: str | None,
        config: ArchiveyConfig | None = None,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
    ) -> None:
        # --- What was opened, and how --------------------------------------------
        self._format = format
        self._streaming = streaming
        self._archive_name = archive_name
        self._config = config if config is not None else DEFAULT_ARCHIVEY_CONFIG
        self._diagnostics_collector = (
            collector if collector is not None else collector_from_config(self._config)
        )
        # The emits the listing makes, whenever it runs (``_listing_work``, a walk
        # step): ``verify_all()`` reports them whether or not the listing ran first.
        self._listing_scope = self._diagnostics_collector.new_scope()
        # A reader made while an outer reader reads its inner archive
        # (``ReaderContext.open_nested``) knows its depth from the start, so the checks
        # its open makes already skip what the outer listing checks.
        self._nested_depth = self._diagnostics_collector.nesting_depth
        # The nest this reader belongs to (``archivey.internal.nesting``). The reader
        # this one reads inside through ``ReaderContext.open_nested``, which shares
        # more of its limits, or ``None``:
        self._nest_outer: BaseArchiveReader | None = enclosing_reader()
        # The reader the caller named with ``open_archive(parent=)``, or ``None``:
        self._nest_parent: BaseArchiveReader | None = (
            take_joining_parent() if self._nest_outer is None else None
        )
        up = self._nest_outer if self._nest_outer is not None else self._nest_parent
        # How many archives sit above this one in its nest, both kinds counted.
        self._nest_level: int = 0 if up is None else up._nest_level + 1
        # The ``on_source_read`` callback and step this reader's source reports to, set
        # by ``open_archive`` once the reader exists. A reader opened with ``parent=``
        # and no callback of its own reports to them.
        self._source_reads: tuple[OnSourceRead, int] | None = None
        # Only descendants retain the root. A root retaining itself would keep
        # its whole listing alive until cyclic garbage collection.
        self._nest_root: BaseArchiveReader | None = (
            None if up is None else up._nest_root if up._nest_root is not None else up
        )
        if up is None:
            # Descendants retain this reader through _nest_root; the account alone
            # must not keep a closed reader's listing alive.
            reader_ref = ref(self)

            def root_size() -> int | None:
                reader = reader_ref()
                # None makes NestDraws.report_pass skip the nest ratio, so it must
                # be unreachable while anything still draws on this account. It
                # is: every member stream and guard that draws keeps its reader,
                # and every descendant keeps the root through _nest_root. A dead
                # reference therefore means no reader of the nest is left.
                # test_streams_keep_the_nest_ratio_after_readers_are_dropped holds
                # this; a change that lets a stream or guard outlive its reader
                # must keep the root alive some other way.
                return None if reader is None else reader._trusted_source_size()

            account = NestAccount(root_size)
        else:
            account = up._nest.account
        # This reader's draws on the nest's totals, under the stricter of the
        # outermost reader's config and its own.
        self._nest: NestDraws = NestDraws(
            account,
            root=(self if self._nest_root is None else self._nest_root)._config,
            own=self._config,
            judges_ratio=self._nest_outer is None,
            # One refusal stamp across the readers archivey opens inside each other
            # (``NestDraws``).
            stamp=(
                None
                if self._nest_outer is None
                else self._nest_outer._nest.refusal_stamp
            ),
        )
        self._member_streams = member_streams
        self._open_site = open_site
        # Salvage mode (``archivey.internal.salvage``): the opener's request, taken
        # like the parent above. ``self._salvage_mode.enabled`` says whether this
        # reader searches past damage, and ``self._salvage_mode.limits`` holds its
        # caps. A repeat reader (an inner archive built again to reach member data)
        # salvages as the first one did and records nothing: the first one did.
        salvage_request = take_salvage_request()
        # The two openers (``open_archive`` and ``ReaderContext.open_nested``) ask
        # for salvage only under a config whose ``salvage`` holds the limits: a
        # nested reader's config is its parent's.
        limits = self._config.salvage
        if salvage_request.requested and limits is None:
            raise AssertionError(
                "a reader was asked to salvage under a config with salvage=None"
            )
        state_cls = QuietSalvageState if salvage_request.repeat else SalvageState
        self._salvage_mode = state_cls(
            requested=salvage_request.requested,
            enabled=salvage_request.requested and salvage_request.supported,
            # Salvage off: the state never searches, so its limits are never read.
            limits=_UNUSED_SALVAGE_LIMITS if limits is None else limits,
            collector=self._diagnostics_collector,
            archive_name=archive_name,
            format_name=format.display_name,
            lost_start=salvage_request.lost_start,
        )
        if (
            salvage_request.requested
            and not salvage_request.supported
            and not salvage_request.repeat
        ):
            emit_salvage_unavailable(
                self._diagnostics_collector,
                archive_name=archive_name,
                format_name=format.display_name,
            )
        # A random, opaque identity token (not id(self), which the allocator can reuse
        # after a reader is garbage-collected — a member of a dead reader must never
        # pass another reader's identity check; and not a plain counter, whose small
        # sequential values invite confusion with member_id or hardcoding).
        self._archive_id = uuid.uuid4().hex
        # The archive's source, recorded by every backend's constructor. The reader owns
        # it: teardown closes it after ``_close_archive``. Also backs
        # ``compressed_source_size``.
        self._source: ArchiveSource | None = None
        # Set by open_archive on the reader it is about to return; read only by the
        # empty-listing check in _publish_materialized. None for a reader built directly.
        self._format_provenance: FormatProvenance | None = None
        # Set by open_archive beside the provenance: the detection result it opened by,
        # served as ``format_info``. None for a reader built directly or under format=.
        self._format_info: FormatInfo | None = None
        # PROBE_/EXTENSION_FORMAT_UNCONFIRMED on a failed read is one provenance fact
        # per reader, not per raised exception — retries must not multiply the
        # diagnostic (or burn retention slots).
        self._unconfirmed_failure_emitted: bool = False
        # Makes the test-and-set of ``_unconfirmed_failure_emitted`` one step.
        self._unconfirmed_failure_lock = threading.Lock()

        # --- Who may call now, and when to close (``ReaderState``) ---------------
        self._state = ReaderState(member_streams=member_streams, open_site=open_site)
        # The last call out after a close() tears the archive down. Weakly: the state
        # belongs to the reader, and a bound method would make a cycle that keeps a
        # closed reader (and its listing) alive until the cyclic collector runs.
        self._state.teardown_hook = WeakMethod(self._teardown_after_call)
        # The same teardown for a member stream's close that drops the last lease.
        self._state.teardown_now = WeakMethod(self._maybe_teardown)
        # Its scope stack tells whether a thread is inside a member-stream call.
        self._state.scopes = self._diagnostics_collector.thread_state()
        self._closed = False
        # The readers ``open_nested`` returned that are still open: ``close()`` closes
        # them first (design D1, one lifetime for every source). Weak: an inner reader
        # the caller dropped unclosed is not kept alive by its outer one.
        # An inner reader leaves the set only when its own teardown completes, so one
        # whose close was interrupted stays for the next ``close()`` to finish. The
        # lock covers add, discard and the drain's snapshot: a teardown on another
        # thread may discard while the drain copies.
        self._nested_readers: weakref.WeakSet[BaseArchiveReader] = weakref.WeakSet()
        self._nested_lock = threading.Lock()
        # Run once, right after teardown completes, on whichever path ran it: close(),
        # the last call out, or a pass's own end. Internal; each must not raise. The
        # fsspec file system drops its collection finalizer here.
        self._after_teardown: list[Callable[[], object]] = []
        # The last ``ArchiveInfo`` a live ``info`` returned (``_archive_info``):
        # what ``cost`` and ``info`` inside a callback answer.
        self._info_snapshot: ArchiveInfo | None = None
        # A backend that shares one underlying handle across member streams (the TAR
        # walk's stream) sets this to a lock under CONCURRENT (and TAR
        # also under streaming). Backends acquire it via ``_handle_guard()`` so the "lock
        # when present, no-op otherwise" branch lives in one place. ``None`` = no shared
        # handle to serialize (default readers, path-per-open backends).
        self._handle_lock: HandleLock | None = None

        # --- The member walk (see ``_pull_member``) ------------------------------
        # There is one walk per reader. Every listing method and every pass reads
        # ``_listed``, so each member is one object, registered once, and
        # ``_iter_members()`` runs once for a walk that completes.
        self._listed: list[ArchiveMember] = []
        # How many members the walk has produced.
        self._walk_position: int = 0
        # The backend's generator, while the walk is unfinished.
        self._walk: Iterator[ArchiveMember | list[ArchiveMember]] | None = None
        # Set when the walk ends, cleanly or on terminal damage.
        self._walk_done: bool = False
        # The index-only report, published once when an upfront walk ends
        # (``_end_walk``): what a peek answers before the listing is published with
        # its links read, and what a pass pins at admission, by reference, so the
        # admission copies nothing under the state lock.
        self._index_report: MemberListReport | None = None
        # The terminal damage the walk ended on, without the frames it was raised
        # through: the reader keeps it for life, and those frames hold the caller's,
        # with any member stream the caller dropped. What a call raises or returns is
        # a copy (``_listing_error``), and extraction tells listing damage (write the
        # prefix, then raise) from a member fault by the copy's mark
        # (``_is_listing_error``), so a pass that ends on the damage never wraps it.
        self._walk_error: CorruptionError | None = None
        # The report the caller was last given (with the report the reader keeps), for
        # as long as the caller holds it.
        self._given_report: tuple[MemberListReport, ref[MemberListReport]] | None = None
        # Makes the check and the store of ``_given_report`` one step. Held for nothing
        # else, so a call never waits for a walk in another thread here.
        self._given_report_lock = threading.RLock()
        # Poisons a streaming walk that failed any other way, since its prefix was
        # already handed out and cannot be walked again.
        self._walk_failure: BaseException | None = None
        # ``_walk_ahead`` met ``_walk_failure``; the next pull raises it as it is.
        self._walk_failure_unraised: bool = False
        # A caller's stop that ended the walk: every later pull raises it again, in
        # both modes (``caller_stop``).
        self._walk_stop: KeptError | None = None
        self._walk_pulling: bool = False
        # Every pull, every pass cursor step and link finalization hold this lock, so
        # the listing calls a CONCURRENT reader runs side by side share the one walk:
        # each reads ``_listed`` at its own position and pulls the next member when it
        # reaches the end. Re-entrant, so a callback that re-enters the walk on
        # the same thread reaches the ``_walk_pulling`` check instead of deadlocking.
        # It is taken after the materialization election, never before it.
        # ``_watch_provider_reentry`` swaps in a ``ProviderAwareRLock``; a reader
        # that never calls it pays only a C ``RLock``.
        self._walk_lock: AbstractContextManager[object] = threading.RLock()
        self._level_refresh_fn: Callable[[], None] | None = (
            self._refresh_member_levels
            if type(self)._refresh_member_levels
            is not BaseArchiveReader._refresh_member_levels
            else None
        )
        # Until a random-access walk ends, ``_walk_built`` keeps every member object it
        # produced and ``_walk_emits`` a log of what the backend emitted typing each
        # position (see ``_pull_replayable``): a walk started over after a failure
        # replays those positions onto the same objects, with their diagnostics already
        # emitted and attached. A streaming walk keeps neither.
        self._walk_built: list[ArchiveMember] = []
        # The longest run of members the walk may yield at once: what this pull is for.
        self._walk_run_length = 1
        self._walk_emits: dict[int, EmitLog] = {}
        # An unused log from a position that emitted nothing (``_pull_replayable``).
        self._spare_emit_log: EmitLog | None = None
        # How many positions have had their presentation checks run.
        self._walk_presented: int = 0
        # The emits of a position whose checks raised part way, so the retry replays
        # them (see ``_register_member``).
        self._presenting: tuple[int, EmitLog] | None = None
        # Name to the member listed under it, or to a list of them in listing order
        # once a second member has that name: a list here always holds two or more. A
        # list per name would be one more object per member for the collector to walk.
        # Read it through ``_listed_named`` or ``_last_by_exact_name``.
        self._listed_by_name: dict[str, ArchiveMember | list[ArchiveMember]] = {}
        # The member id of each member the walk yielded and ``_drop_listed`` then took
        # out of the listing; extraction does not place them, and drops what it staged
        # for them (``ExtractionCoordinator._stage_then_place``).
        self._dropped_listed: set[int] = set()
        # Members the end of a revising walk fails (``_REVISES_YIELDED_MEMBERS``), in
        # the index's order, with why: the walk's error is the first of them, and
        # extraction gives each its result.
        self._failed_at_end: list[tuple[ArchiveMember, CorruptionError]] = []
        # What the listing work after the walk had emitted when a call raised out of it:
        # by member id for a data-stored link target, under ``None`` for an empty
        # listing, under ``_FOUND_IN_DAMAGE_KEY`` for a by-name lookup in a damaged
        # listing; or the exception of the caller's callback that ended it
        # (``_record_once``).
        self._refused_emits: dict[int | None, EmitLog | KeptError] = {}
        # The id of the last member a walk listed before it ended on damage, whose
        # recorded size nothing vouches for (``_end_walk``); ``None`` otherwise.
        self._size_unvouched: int | None = None
        # The positions in ``_stream_checks_unreached`` whose report has gone through
        # (``_judge_found_by_name``).
        self._found_in_damage_reported: set[int] = set()
        # The compressed streams the members sit in that a walk which ended on damage
        # had not read to their end (``_end_walk``), so their checks never ran, each
        # with its codec stream.
        self._stream_checks_unreached: tuple[
            tuple[StreamFormat, BinaryIO | None], ...
        ] = ()
        # By member id, the positions in ``_stream_checks_unreached`` of the streams a
        # lookup of that member reads through, its chain of links included
        # (``_chain_unreached_streams``).
        self._found_in_damage_streams: dict[int, frozenset[int]] = {}
        # The same for a chain that stops at a link with no target: the streams so
        # far, and that link. Read only while the link still has no target.
        self._found_in_damage_waiting: dict[
            int, tuple[frozenset[int], ArchiveMember]
        ] = {}
        # The published listing (``_publish_materialized``); ``None`` until then.
        self._materialized: _Materialized | None = None
        self._listing_tracker = ListingLimitTracker(
            self._config.listing_limits,
            # A reader ``open_nested`` builds draws no members: they reach the
            # outermost listing as its members, and it draws them.
            budget=self._nest if self._nest_outer is None else None,
            outer=None
            if self._nest_outer is None
            else self._nest_outer._listing_tracker,
            owner=self._nest.refusal_stamp,
        )
        # What one listing pass decodes (``ListingLimits.max_decoded_bytes``), and what
        # a decode stage draws from: that and the reader's budget (``_budget_drawn``).
        # A reader ``open_nested`` builds also draws from the outer listing's count
        # while that listing runs (``ListingDecodeCount``).
        decode_cap = self._config.listing_limits.max_decoded_bytes
        self._listing_decode = (
            ListingDecodeCount(
                decode_cap,
                parent=None
                if self._nest_outer is None
                else self._nest_outer._listing_decode,
                owner=self._nest.refusal_stamp,
            )
            if decode_cap is not None
            else None
        )
        self._stage_draws = StageDraws.of(self._nest, self._listing_decode)
        # The ratio guard on the archive's own decode, the last one of a salvage
        # walk's (:meth:`_codec_stage`). Weak: the stream over it owns it.
        self._codec_guard: weakref.ref[DecodeRatioGuard] | None = None
        # How close this reader came to each reader-lifetime limit (private; read by
        # the scan script and ``archivey extract --dry-run``).
        self._usage = ResourceUsageRecorder()
        self._usage.watch_listing(self._listing_tracker)
        self._note_reader_backend(format)
        # A streaming reader's one forward pass: whether it has started, and the
        # shared iterator every caller of ``_begin_forward_pass`` gets.
        self._forward_pass_started: bool = False
        self._progressive_gen: Iterator[ArchiveMember] | None = None

        # --- Checks that span several members (``verify_all``) -------------------
        # The ids of the members the last ``verify_all()`` call read into a failed
        # check that spans members (``SpanningCheckError``), and of those it covers.
        # They may sit at their ceiling, so the next call reads them again by this.
        self._spanning_retry: set[int] = set()
        # Failed spanning checks no read raised, because a member's own error took
        # priority (``_note_unraised_spanning``); ``verify_all()`` takes them. One per
        # check, keyed by the backend's name for it, so repeated reads of the same
        # damaged member keep one error, not one per read.
        self._unraised_spanning: dict[object, SpanningCheckError] = {}
        # Spanning checks that damage keeps from running (``_note_spanning_unreachable``),
        # by the backend's name for the check. Unlike ``_unraised_spanning`` these
        # last as long as the reader: a random-access listing is walked once, so a
        # later ``verify_all()`` must still return the members they cover. A check
        # that passes later takes its entry out (``_spanning_check_ran``).
        self._spanning_unreachable: dict[object, SpanningCheckError] = {}
        # Where the outer codec stood when a walk ended without raising and without its
        # checksum having covered the walk (``_raise_members_the_codec_checked``), so
        # that ``verify_all()`` decodes once more to there (``_run_outer_codec_check``);
        # ``None`` otherwise.
        self._codec_unchecked_to: int | None = None

        # --- Solid runs (``_solid_run``) -----------------------------------------
        # How far open() has decoded each solid run. The first open that decodes again
        # bytes an earlier one decoded records SOLID_OPEN_REDECOMPRESSES (an INFO log
        # line); later ones only escalate it, the rule for every once-per-reader code
        # (``escalate_only``).
        self._solid_decoded: dict[Hashable, _SolidDecoded] = {}
        # Per run, every open judged but not yet settled:
        # ``_note_solid_open`` adds it, ``_settle_solid_open`` moves it into
        # ``_solid_decoded`` once the open succeeded, or drops it when it failed.
        self._solid_inflight: dict[Hashable, list[SolidRun]] = {}
        # Per run, the bytes of each stream's member while it is open, for a backend
        # that reports where a stream stopped (``SolidRun.reports_stop``): it may read
        # that far, so another open counts it as decoded until ``_solid_open_stopped``.
        self._solid_claims: dict[Hashable, list[tuple[int, int]]] = {}
        self._solid_redecode_reported = False
        self._solid_decoded_lock = threading.Lock()

        # --- Decompression-ratio limits (``_hold_to_ratio``) ---------------------
        # A counter wrapping the raw compressed source, set by a backend that decompresses
        # a stream source; backs compressed_bytes_consumed (the live decompression-ratio
        # denominator for a source whose total size is not cheaply knowable).
        self._compressed_input_counter: CountingReader | None = None
        # What open() and stream_members() streams have decoded, for the archive-wide
        # ratio they are held to.
        self._read_ratio_tally = _new_read_ratio_tally()

        # --- Measurement ---------------------------------------------------------
        # Opt-in benchmark counters (see archivey.internal.measurement). When measurement
        # is off these stay None and wrap helpers are identity — zero hot-path overhead.
        self._measure = measurement_enabled()
        self._decompressed_counter: ByteCounter | None = (
            ByteCounter() if self._measure else None
        )
        self._seek_counter: SeekCounter | None = (
            SeekCounter() if self._measure else None
        )

    # --- Backend contract: the abstract hooks, and the optional _translate_exception --

    @abstractmethod
    def _iter_members(self) -> Iterator[ArchiveMember | list[ArchiveMember]]:
        """Yield every member once, in archive order.

        A backend with an index to read ahead in may yield a run of plain members as one
        list, of at most ``_walk_run_length`` (read before each run), which costs less
        per member. Plain means a file or directory about which the backend emits
        nothing, building the run included, and that is current and no link. A run is
        registered without :meth:`_register_member`, so a backend that overrides that
        one must not yield runs.

        The base calls this once per reader for a walk that completes, and every listing
        method and pass reads what it yielded (see ``_pull_member``), so a member is typed
        once and is one object.

        **Order stability is still required:** a random-access walk that fails part-way
        on anything but archive damage (a listing limit, an interrupt) is discarded, and
        the next call walks again. ``member_id`` is the enumeration position, so that
        second walk must yield the same members in the same order.
        """
        ...

    @abstractmethod
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        """Open ``member``'s data (no link following) and say how to serve it.

        Backends return ``_member_parts(raw, member.name, ...)``. The caller serves the
        parts with one handle: ``reader.open()`` builds it (``_member_stream``), and a
        lazy handle takes them over on its first read (``_lazy_member_stream``). Code
        that reads the member itself calls ``_open_member_handle``.

        **Reentrancy invariant (random-access backends).** For a backend that advertises
        independent member open (``streaming=False``, byte-range / independent access,
        as ZIP and single-file do), this method MUST be a function of
        ``(member, shared source)`` only:

        - it MUST NOT keep unsynchronized per-open scratch on ``self`` that another
          concurrent open can overwrite;
        - synchronized shared bookkeeping (leases, password caches, handle locks) is
          permitted;
        - any archivey-owned byte-range access MUST go through a
          :class:`~archivey.internal.streams.streamtools.SharedSource` view (see
          ``dev-docs/topics/concurrency.md``).

        Immutable, already-materialized state (the member list / name index) MAY be read
        read-only. Backends whose member addressing is owned by an external library that
        already coordinates the shared handle are not required to route through an
        archivey ``SharedSource`` view, but archivey-owned reader state still MUST NOT
        hold unsynchronized per-open scratch.

        Concurrent ``open`` is supported when the reader declared concurrency
        (``MemberStreams.CONCURRENT``, from ``open_archive(concurrent_operations=True)``):
        first-touch materialization is coordinated
        (wait/share), and after the snapshot is published workers may fan out. Forward-only
        / streaming passes remain single-owner. See ``dev-docs/investigations/parallel-reader.md``.
        """
        ...

    def _translate_exception(self, exc: Exception) -> ArchiveyError | None:
        """Map a raw exception (from a codec/library while reading a member) to an
        ``ArchiveyError`` subclass, or return ``None`` to let it propagate unchanged.

        This is the backend's per-library translator hook (see ``topics/errors.md`` and
        CONTRIBUTING). The default translates nothing; backends override it to map their
        library's known exceptions. It MUST NOT contain a catch-all that converts any
        ``Exception`` — an unrecognized error returns ``None`` so it surfaces and can be
        mapped deliberately.
        """
        return None

    @abstractmethod
    def _get_archive_info(self) -> ArchiveInfo:
        """The archive-level facts: format, solidity, comment, cost.

        Served as :attr:`info`, and read for :attr:`cost` and the archive comment
        unless a backend overrides :meth:`_cost_receipt` or :meth:`_archive_comment`.
        It may be called many times.
        """
        ...

    @abstractmethod
    def _close_archive(self) -> None:
        """Release what the backend built: its handles, pipes and processes.

        Teardown calls it once, after the last member stream has closed and before the
        base closes ``_source`` (:meth:`_maybe_teardown`).
        """
        ...

    # --- Backend helpers: error translation and the shared-handle lock ----------------

    def _handle_guard(self) -> AbstractContextManager[object]:
        """Hold the backend's shared-handle lock if one is set, else a no-op context.

        Collapses the repeated ``if self._handle_lock is not None: with lock: … else: …``
        branch that every shared-handle backend otherwise copy-pastes (and can forget to
        keep in sync on one arm).
        """
        return self._handle_lock if self._handle_lock is not None else nullcontext()

    def _raise_translated(
        self,
        exc: Exception,
        member_name: str | None = None,
        *,
        stamp_encryption: bool = True,
    ) -> NoReturn:
        """Translate ``exc`` via ``_translate_exception``, stamp context, and raise.

        The single backend-side error boundary (the out-of-stream counterpart of
        ``ArchiveStreamImpl._fail``): an already-typed ``ArchiveyError`` is stamped and
        re-raised as-is; an over-read (``OverReadError``) is raised as itself,
        unstamped, before the translator, because a stream broke the read contract,
        which is never damage in the data; a closed source (``as_closed_source_error``)
        raises a usage error naming ``member_name``, as it does inside a member stream;
        a raw exception the translator recognizes is stamped and raised chained to the
        original; an unrecognized exception propagates unchanged (the catch-all-free
        rule in CONTRIBUTING). ``stamp_encryption=False`` skips member stamping for
        ``EncryptionError`` (ZIP's password errors carry their own message and must
        not be reattributed).
        """
        if from_source_callback(exc):
            # The caller's own, such as from ``on_source_read``: not stamped, even
            # when it is an ``ArchiveyError``.
            raise exc
        if isinstance(exc, ArchiveyError):
            self._stamp_error_context(exc, member_name)
            raise exc
        if isinstance(exc, OverReadError):
            # A stream broke the read contract (``archive_stream._translation``):
            # raised as itself, never offered to the translator.
            raise exc
        closed = as_closed_source_error(exc, member_name)
        if closed is not None:
            # Checked before the backend's translator, which may map every ValueError
            # to corruption (ZIP's bad-offset rule).
            raise closed from exc
        if from_source_read(exc):
            raise exc
        translated = self._translate_exception(exc)
        if translated is None:
            raise exc
        if stamp_encryption or not isinstance(translated, EncryptionError):
            self._stamp_error_context(translated, member_name)
        raise translated from exc

    def _translated_errors(
        self,
        member_name: str | None = None,
        *,
        stamp_encryption: bool = True,
    ) -> AbstractContextManager[None]:
        """Context manager routing any exception from the body through ``_raise_translated``.

        Backends wrap every direct call into their underlying library with this instead
        of hand-rolling the translate/stamp/raise tail per site — the pattern that
        repeatedly drifted (one site catching a narrower tuple than its siblings).
        Take the boundary OUTSIDE ``_handle_guard()`` so translation and stamping never
        run while a shared-handle lock is held. ``BaseException`` (KeyboardInterrupt,
        GeneratorExit) passes through untouched.
        """
        return _TranslatedErrorBoundary(self, member_name, stamp_encryption)

    # --- Live member streams and teardown ---------------------------------------------

    def _seek_declared(self) -> bool:
        """Whether the caller asked for seekable member streams
        (``open_archive(seekable_members=True)``): the most a member stream may offer.
        Also true while ``open_nested`` opens its member, on its thread."""
        return self._state.seekable or _SEEK_FOR_NESTED.get() is self

    def _register_public_stream(
        self,
        stream: ArchiveStreamImpl,
        token: LiveStreamReservation | None = None,
    ) -> ArchiveStreamImpl:
        """Admit ``stream`` under the live-stream gate and attach lease release on close.

        ``token`` is a reservation already taken (eager ``open()``); the bind raises
        the closed error when ``close()`` came after the reservation, and the stream is
        then closed here. Without ``token`` this acquires a new slot (the extraction
        coordinator re-opening a retyped member). A ``stream_members()`` pass's streams
        do not come here: the pass winds them down itself.

        The gate also records the stream, weakly and in open order, for ``close()``
        to close if the caller has not (``TarFile.close()`` invalidates its member
        streams too; ``ZipFile.close()`` leaves them readable). A stream the caller
        drops without closing is closed by its finalizer
        (``ArchiveStreamImpl.__del__``), and ``close()`` runs the hook below in its
        ``finally``.
        """
        # Capture the identity token, not the stream. The stream holds this hook, so a
        # hook that referenced the stream would make a cycle, and a dropped stream would
        # then wait for the cyclic collector to be closed, holding its file descriptor
        # until it ran.
        stream_id = id(stream)
        state = self._state

        def _lease_drop() -> bool:
            return state.release_live_stream_id(stream_id)

        # The lease drop goes on before the stream is published: a close() on another
        # thread (or from a callback) right after the bind closes the stream, and its
        # lease must go with it. Before the bind it is a no-op: the stream is not
        # registered, so there is no lease to release. The stream's close runs it
        # once, after the inner close (``ArchiveStreamImpl._finish``).
        stream._lease_drop = _lease_drop
        # Each call on the stream that may reach its inner layers takes the stream's
        # call claim, so no close runs the inner close under it.
        stream._bind_reader(state)
        if token is None:
            self._state.acquire_live_stream(stream)
        else:
            # Raises the closed error when close() came after the reservation (and
            # drops the reservation's lease): the stream is never published, and
            # open()'s cleanup of an unbound stream closes it, keeping the closed error
            # primary if that close fails too.
            self._state.bind_live_stream(token, stream)
        return stream

    def _teardown_after_call(self, entry_exc: BaseException | None) -> None:
        """What ``close()`` deferred, run by the call that leaves last after it: the
        pass wind-down, the member streams' closes, then teardown.

        It runs in that call's ``finally``. A teardown failure never replaces an error
        the call is already raising: it becomes the ``__cause__`` of the closed error,
        or a note on any other error, and is logged. A call that is returning normally
        raises it instead.

        ``entry_exc`` is the exception the thread was handling when the call took its
        token (``OperationToken.entry_exc``): a call that returns inside its caller's
        ``except`` block sees that one in flight, and is returning normally. So is a
        pass generator closed at a yield (``GeneratorExit``): its ``close()`` caller
        gets the teardown error.
        """
        in_flight = sys.exception()
        propagating = (
            None
            if in_flight is entry_exc or isinstance(in_flight, GeneratorExit)
            # A caller's callback stop: the note goes on what the caller sees.
            else None
            if in_flight is None
            else as_raised_to_caller(in_flight)
        )
        try:
            # What close() deferred while this call ran: the pass wind-down and the
            # member streams' closes, then teardown. Each step is claimed once.
            self._maybe_teardown(self._finish_stream_shutdown_step())
        except Exception as exc:
            if propagating is None:
                raise
            logger.warning(
                "Closing the archive after a call failed: %s", exception_detail(exc)
            )
            if is_closed_reader_error(propagating) and propagating.__cause__ is None:
                propagating.__cause__ = exc
            else:
                propagating.add_note(
                    "Closing the archive after this call also failed: "
                    + exception_detail(exc)
                )

    def _internal_member_opens(self) -> _InternalMemberOpens:
        """Context manager: library-internal opens are exempt from the live-stream gate."""
        return _InternalMemberOpens(self._state)

    def _maybe_teardown(self, pending: BaseException | None = None) -> None:
        """Run archive teardown outside lifecycle state once the last lease drops.

        ``pending`` is a failure from ``close()``'s own steps before teardown: the pass
        wind-down, the member-stream close, or both, combined (``caller_stop.combined``):
        a caller's stop alone, with the other failure as a note, else one
        ``ExceptionGroup``. A teardown failure is combined with it the same way. Teardown is
        never retried; the lifecycle is marked complete even when ``_close_archive``
        fails.
        """
        if not self._state.claim_teardown():
            if pending is not None:
                raise pending
            return
        # The failures of closes no caller asked for (a close handed to another
        # call, queued on the shared handle, a pass's cleanup run on another call's
        # way out): raised here, with what this close raises.
        for failure in self._state.take_close_failures():
            pending = (
                failure
                if pending is None
                else combined(pending, failure, "closing member streams failed")
            )
        teardown_exc: Exception | None = None
        try:
            try:
                try:
                    # A walk stopped part-way: close it before the backend, so its
                    # ``finally`` blocks run now, on an open archive, and not when a
                    # collector gets to the generator (on PyPy, not on one collect).
                    # Its members keep ``member_state_final`` false: closing stops the
                    # listing, it does not complete it.
                    self._close_walk()
                finally:
                    self._close_archive()
            finally:
                # After the backend: whatever it built reads through the source, so the
                # source goes last. It closes only what archivey opened or built.
                source = self._source
                if source is not None:
                    source.close()
        except Exception as exc:  # noqa: BLE001 - combine with pending close() failure
            # Held, not swallowed: every path below raises it. Exception, not
            # BaseException: an interrupt propagates alone, through the finally.
            teardown_exc = exc
        finally:
            # What a reader inside another one kept is no longer the nest's.
            self._listing_tracker.leave_nest()
            # Also on an interrupt: teardown is never retried, so it is complete either way.
            self._state.complete_teardown()
            # Taken, not just run: teardown runs once, and a hook that names this
            # reader would otherwise keep it in a cycle after it closed.
            hooks, self._after_teardown = self._after_teardown, []
            for hook in hooks:
                hook()
        if pending is not None and teardown_exc is not None:
            raise combined(
                pending,
                teardown_exc,
                "close-time cleanup and archive teardown both failed",
            )
        if pending is not None:
            raise pending
        if teardown_exc is not None:
            raise teardown_exc

    # --- Data passes: the (member, stream) pairs behind stream_members() --------------

    def _drive_pass_streams(
        self,
        members: Iterator[ArchiveMember],
        *,
        open_member: Callable[[ArchiveMember], ArchiveStreamImpl | None],
        cleanup: Callable[[], None] | None = None,
        after_members: Callable[[], None] | None = None,
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        """Shared close-previous / open / yield / finally driver for ``_iter_with_data``.

        Backends supply an ``open_member`` hook (return ``None`` for non-file members)
        and an optional ``cleanup`` for pass-scoped resources (solid block, ``unrar``
        pipe).

        The previous member's stream is normally closed already when the next member
        is pulled: ``_iter_stream_members`` closes each stream it hands out before the
        walk moves (``_move_on``). The close here catches the one it does not reach, a
        stream another wrapper took over and closed unread (``_reporting_stream``), so
        no stream the pass opened outlives it.

        The driver **always** closes the last still-open stream in its ``finally``
        before running ``cleanup`` — never tear down a solid block / pipe under a live
        member wrapper. It closes as the stream's owner (``_close_owned``), whose close
        claim makes a second close, such as the pass's wind-down, a no-op.
        """
        previous: ArchiveStreamImpl | None = None
        has_excluded = bool(self._config.formats.exclude)
        try:
            for member in members:
                if previous is not None:
                    # The pass's own close (``_close_owned``): see _iter_stream_members.
                    previous._close_owned()
                    previous = None
                # A member whose method the policy excludes gets a stream that
                # raises the refusal when read, and the backend's hook is not asked
                # to open one: its decoder never starts.
                stream = (
                    self._refused_member_stream(member)
                    if has_excluded and pass_has_data(member)
                    else None
                )
                if stream is None:
                    stream = open_member(member)
                if stream is not None:
                    previous = stream
                    self._apply_recovery_level(stream)
                yield member, stream
            if after_members is not None:
                after_members()
        finally:
            if previous is not None:
                previous._close_owned()
            if cleanup is not None:
                cleanup()

    def _watch_provider_of(self, passwords: _PasswordCandidates | None) -> None:
        """:meth:`_watch_provider_reentry` for a built-in reader given ``passwords``,
        when they include a provider: listing finalization may ask it for a link
        target's password while it holds the walk lock."""
        if passwords is not None and passwords.has_provider():
            self._watch_provider_reentry(passwords.in_provider_call_on)

    def _watch_provider_reentry(self, check: Callable[[int | None], bool]) -> None:
        """Refuse a wait from inside a password provider its holder runs: on the
        reader state's waits and on the walk lock (``ProviderAwareRLock``)."""
        self._state.provider_reentry = check
        self._walk_lock = ProviderAwareRLock(self._state)

    def _iter_with_data(
        self, copies: FileCopyPass = DEFAULT_FILE_COPY_PASS
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        """Yield (member, stream) pairs in archive order; backs ``stream_members``.

        The members come from one of three places:

        - A streaming reader's shared progressive pass (``_begin_forward_pass``):
          members and data together, nothing materialized first.
        - The walk itself, on a random-access reader whose listing is a scan of the
          data (:meth:`_pass_reads_through_walk`) and whose walk has not ended. The
          walk and the data share one pass: each member is registered and yielded,
          and its data is read through the walk (:meth:`_open_member_in_walk`) before
          the walk parses the next header, so every read goes forward. Members are
          registered as they arrive, so ``members()`` afterwards serves the same list,
          and a hardlink links to an earlier member only, as in the streaming pass.
        - Otherwise the materialized listing (``_materialize_members()``), with its
          links finalized first; its data is read in archive order, one forward sweep
          after one seek back to the first member.

        The yielded stream is only valid until the iterator advances (see the
        ``stream_members`` rows in ``dev-docs/topics/reading-members.md``); it is
        ``None`` for every member :func:`pass_has_data` rejects. A member with data gets
        :meth:`_pass_member_stream`'s stream, except in a pass through the walk.

        A backend whose members share one decoder or process across the pass (7z's
        folders, RAR's ``unrar`` pipe) overrides this: its pass owns that decoder,
        and walks :meth:`_listed_members` rather than the materialized listing, so
        links are finalized after the pass and link bytes the pass reads are not
        decoded twice. A backend that only needs another stream per member overrides
        :meth:`_pass_member_stream`. That hook may also serve members from a resource
        the backend's own override sets up for the pass before it delegates here
        (RAR's nonsolid batches): only this method calls the hook.

        The default's streams are **lazy**: the member's data is opened on the first
        read, not at yield time. A consumer that skips a member (a ``stream_members``
        selector, a filtered extraction) therefore pays nothing for it — no seek to its
        data, no decompressor setup — and an open-time error (e.g. a wrong password)
        surfaces only if the member is actually read, not merely iterated past. The
        exception is a symlink under ``read_link_targets``: its target is read when the
        pass reaches it, before the selector runs (link finalization read the same bytes
        at EOF before), so a strict policy can raise its target diagnostics there.

        ``copies`` matters only to a backend with file copies (RAR, which overrides
        this); ``_iter_stream_members`` applies ``copies.streams`` for every backend.
        """
        report: MemberListReport | None = None
        members: Iterator[ArchiveMember]
        # Where a random-access pass that reads through the walk opens its data
        # (``_open_member_in_walk``); None for the other two sources.
        in_walk: Callable[[ArchiveMember], MemberStreamParts] | None = None
        if self._streaming:
            members = self._begin_forward_pass()
        elif not self._walk_done and self._pass_reads_through_walk():
            # Its own cursor over the reader's one walk: a pass abandoned early does
            # not make the next one start part-way.
            members = _ProgressivePassIterator(self)
            in_walk = self._open_member_in_walk
        else:
            report = self._materialize_members().report
            members = iter(report.members)

        def _open(member: ArchiveMember) -> ArchiveStreamImpl | None:
            # Only a symlink whose target may be its data has a target to read.
            if self._LINK_TARGETS_IN_DATA and member.type is MemberType.SYMLINK:
                self._read_pass_link_target(member)
            if not pass_has_data(member):
                return None
            if in_walk is not None:
                small = self._small_member_stream(member, in_walk)
                if small is not None:
                    return small
                return self._lazy_member_stream(member, in_walk, register=False)
            return self._pass_member_stream(member)

        def _raise_report_error() -> None:
            if report is not None and report.error is not None:
                self._raise_listing_error()

        yield from self._drive_pass_streams(
            members,
            open_member=_open,
            after_members=_raise_report_error,
        )

    def _decode_ahead_threads(self) -> int:
        """How many threads this pass may decode ahead on; 0 for none.

        ``config.decode_threads``, unless reading ahead costs something: a source whose
        seeks do (it reads several places in turn), or one of unknown size, whose bytes
        read so far are the ratio guard's denominator (:meth:`_live_consumed`). A
        pass over an archive inside another one is left alone too, since the outer
        one's decode is the slow part, and so is one whose decoders run in a child.
        """
        config = self._config
        source = self._source
        threads = config.decode_threads
        if threads == "auto":
            threads = usable_cpus()
        if (
            threads < 2
            or config.process_isolation is ProcessIsolation.NATIVE_DECODERS
            or source is None
            or not source.seekable()
            or source.seek_is_expensive
            or self._nest_outer is not None
            or self._live_consumed() is not None
        ):
            return 0
        return threads

    def _pass_listing(self) -> Sequence[ArchiveMember]:
        """The members a random-access data pass will yield, listed now."""
        return self._materialize_members().report.members

    def _ask_ahead(
        self, selector: Callable[[ArchiveMember], bool]
    ) -> CollectionSelector | None:
        """The caller's predicate asked about every member now, once each and in archive
        order, so that no thread decodes a member the pass leaves out. ``None`` when
        nothing is decoded ahead, or the members are not listed yet: the pass then asks
        as each member comes. It does so too if a link is not final: its data, which the
        pass reads, can show that it is a file, and the predicate must see what the pass
        yields.
        """
        if (
            not self._DECODES_AHEAD
            or self._streaming
            or self._pass_reads_through_walk()
            or not self._decode_ahead_threads()
        ):
            return None
        listing = self._pass_listing()
        if any(m.is_link and not m.member_state_final for m in listing):
            return None
        return CollectionSelector(
            [member for member in listing if selector(member)],
            record=False,
        )

    def _pass_member_stream(self, member: ArchiveMember) -> ArchiveStreamImpl:
        """The stream a data pass yields for ``member``, which has data. Lazy by
        default (see :meth:`_iter_with_data`)."""
        small = self._small_member_stream(member)
        if small is not None:
            return small
        return self._lazy_member_stream(member, register=False)

    def _read_pass_link_target(self, member: ArchiveMember) -> None:
        """A data pass has reached ``member``: read its link target before yielding it.

        A streaming pass resolves links when it ends, after the caller has had the
        member. The read here serves two needs. In ZIP, a reparse point whose data is
        not a link buffer is a file, and the caller needs its stream now (the 7z pass
        does the same read). In every format that stores the target as data, an
        unreadable one (damaged, or in a method or codec this install cannot decode)
        must be reported before the link is handed out. A random-access listing has
        read it already (the memo, or the unreadable flag, makes this a no-op).

        An unreadable target is reported here rather than left to link finalization: a
        pass the caller leaves early, or one a later member stops, never finalizes,
        and a strict policy must refuse before the link is handed out. Finalization
        skips a link already reported as unreadable.

        The read is the listing's work, done early, so what it emits counts in the
        listing's diagnostics (``_listing_scope``), as finalization's would.
        """
        if (
            not self._config.read_link_targets
            or member.type is not MemberType.SYMLINK
            # Already read and reported; reading it again would only re-raise.
            or member._link_target_unreadable
        ):
            return

        def _read() -> None:
            try:
                self._fill_link_target_locked(member)
            except UNREADABLE_LINK_TARGET_ERRORS as exc:
                if from_source_callback(exc):
                    raise
                self._report_unreadable_link_target(member, exc)

        with self._diagnostics_collector.inside(self._listing_scope), self._walk_lock:
            self._record_once(member._member_id, _read)

    def _check_member_method(self, member: ArchiveMember) -> None:
        """Raise :class:`UnsupportedFeatureError` if ``config.formats`` excludes a
        method in ``member``'s compression chain, or bars the package that decodes it.

        Every path that hands out or reads a member's data calls it before the
        member's decoder runs: :meth:`_open_member_handle`, :meth:`_lazy_member_stream`,
        a data pass (:meth:`_drive_pass_streams`) and a link target read
        (:meth:`_read_link_target_data`, and the 7z pass's own capture).

        A file whose data is another member's (a RAR5 file copy, listed ``STORED``
        with that member as its ``link_target_member``) is checked by the member
        whose data is decoded.
        """
        formats = self._config.formats
        if not formats.exclude and formats.providers is None:
            return
        decoded = member
        if member.type is MemberType.FILE and member.link_target_member is not None:
            decoded = member.link_target_member
        chain = member.compression
        if decoded is not member:
            chain += decoded.compression
        excluded = formats._excluded_methods(chain)
        if not excluded:
            for method in chain:
                barred = formats._codec_refusal(method.algo)
                if barred is not None:
                    raise UnsupportedFeatureError(
                        f"{quoted(member.name)}: {barred}.",
                        source_format=self._format,
                        archive_name=self._archive_name,
                        member_name=member.name,
                    )
            return
        subject = (
            f"{quoted(member.name)} is"
            if decoded is member
            else f"{quoted(member.name)} copies {quoted(decoded.name)}, which is"
        )
        them = "it" if len({entry for _, entry in excluded}) == 1 else "them"
        if all(method == entry for method, entry in excluded):
            names = ", ".join(repr(m) for m, _ in excluded)
            message = (
                f"{subject} compressed with {names}, which ArchiveyConfig.formats "
                f"turns off: exclude= lists {them}."
            )
        else:
            # The member's method is not the entry: name both, so the message
            # matches the member's ``compression``.
            names = "; and ".join(
                f"{m!r}" if m == entry else f"{m!r}, which decodes with {entry!r}"
                for m, entry in excluded
            )
            message = f"{subject} compressed with {names}; exclude= lists {them}."
        raise UnsupportedFeatureError(
            message,
            source_format=self._format,
            archive_name=self._archive_name,
            member_name=member.name,
        )

    def _reports_member_read(self, member: ArchiveMember) -> bool:
        """Whether a read of ``member``'s data reports something first
        (:meth:`_report_member_read`). The default reports nothing."""
        return False

    def _report_member_read(self, member: ArchiveMember) -> None:
        """Emit what a read of ``member``'s data reports before its bytes, such as a
        header that failed its checksum (``MEMBER_HEADER_DAMAGED``).

        :meth:`open` calls it before the member opens, and a data pass on the
        member's first read (:meth:`_reporting_stream`), never the listing: under a
        policy that raises, the read of that member is refused and the listing and
        every other member stay as they are. Called only when
        :meth:`_reports_member_read` says so.
        """

    def _reporting_stream(
        self, member: ArchiveMember, inner: ArchiveStreamImpl
    ) -> ArchiveStreamImpl:
        """A pass's stream for ``member`` that runs :meth:`_report_member_read` on its
        first read and then reads ``inner``, which it takes over
        (:meth:`ArchiveStreamImpl._collapse_nested`). Closed unread, it reports
        nothing and does not close ``inner``, which was never opened either (a pass's
        streams are lazy) and holds nothing. The pass closes it all the same
        (:meth:`_drive_pass_streams`)."""

        def _open() -> BinaryIO:
            self._report_member_read(member)
            return inner

        return self._wrap_member_stream(
            member.name, _open, size=member.size, track_output=False, seekable=False
        )

    def _refused_member_stream(self, member: ArchiveMember) -> ArchiveStreamImpl | None:
        """A pass's stream for ``member`` when its method is excluded: one that raises
        the refusal on its first read, as a lazy stream raises an open error. ``None``
        when the member may decode."""
        try:
            self._check_member_method(member)
        except UnsupportedFeatureError as exc:
            refusal = exc

            def _refuse() -> BinaryIO:
                raise refusal

            return self._wrap_member_stream(
                member.name, _refuse, size=member.size, track_output=False
            )
        return None

    def _lazy_member_stream(
        self,
        member: ArchiveMember,
        open_member: Callable[[ArchiveMember], BinaryIO | MemberStreamParts]
        | None = None,
        *,
        track_output: bool = False,
        register: bool = True,
    ) -> ArchiveStreamImpl:
        """A stream over ``member``'s data that defers ``_open_member`` to the first read.

        Closing it before any read never opens the member at all. ``_open_member``
        returns the member's parts, and this handle takes them over
        (:meth:`ArchiveStreamImpl._adopt`): it is the only handle the member gets.
        ``open_member`` replaces it, and may return a raw byte stream instead: then
        ``track_output=True``, because nothing inside the opener counts the bytes.
        Deferral does not change what a failed open raises — only when.

        ``register=False`` is for a data pass's streams: the pass holds the live-stream
        slot for all of them (:meth:`_iter_stream_members`), so they are not admitted
        one by one.
        """
        opener = self._open_member if open_member is None else open_member

        def _open() -> BinaryIO | MemberStreamParts:
            self._check_member_method(member)
            return opener(member)

        if track_output:
            stream = self._wrap_member_stream(
                member.name, _open, size=member.size, seekable=self._seek_declared()
            )
        else:
            # ``_wrap_member_stream`` with none of its options, built directly: one
            # such stream per member of a pass. Saves about 2% of a 2,000-member pass
            # (Ir, 12-11: stored ZIP streaming 970M -> 950M, TAR random access 963M ->
            # 942M). Keep the arguments in step with ``_wrap_member_stream``'s
            # ``ArchiveStreamImpl(...)`` call. ``_open_member`` already counts the
            # bytes, in ``_member_parts``.
            stream = ArchiveStreamImpl(
                _open,
                translate=self._translate_exception,
                stamp=functools.partial(
                    self._stamp_error_context, member_name=member.name
                ),
                lazy=True,
                seekable=self._seek_declared(),
                size=member.size,
                collector=self._diagnostics_collector,
                archive_name=self._archive_name,
                member_name=member.name,
            )
        return self._register_public_stream(stream) if register else stream

    # --- Decompression-ratio limits on the streams the caller reads -------------------

    def _ratio_limits(self) -> DecoderLimits:
        """The ratio fields this reader's decodes are held to: its config's, with
        ``max_ratio`` the stricter of its own and the nest's where the nest ratio
        judges it (a child cannot loosen it, and its guards report to the nest)."""
        limits = self._config.decoder_limits
        nest_ratio = self._nest.max_ratio
        if nest_ratio is not None and (
            limits.max_ratio is None or nest_ratio < limits.max_ratio
        ):
            return replace(limits, max_ratio=nest_ratio)
        return limits

    def _hold_to_ratio(
        self,
        stream: ArchiveStreamImpl | None,
        member: ArchiveMember,
        *,
        counted_as: ArchiveMember,
    ) -> None:
        """Hold a member stream ``open()`` or ``stream_members()`` gives the caller to
        ``decoder_limits.max_ratio``, as extraction holds what it writes
        (:class:`MemberRatioCheck`). ``member`` is the member whose data it reads;
        ``counted_as`` is the member the caller asked for, which the archive-wide
        total counts the output under.

        The two differ for a link the read follows and for a file copy, whose bytes
        are another member's. The per-member rule judges ``member``'s output against
        its own compressed size. The archive-wide total counts each member the caller
        reads, so N links or copies of one member's data count N times: they are N
        times its bytes handed out, and one small header each in the archive.

        ``stream=None`` is a :class:`SmallMemberStream` as a pass hands it out: only
        what counts whether it is read or not is counted now. The stream counts or
        holds the rest when it is read, or when it becomes ordinary.

        Extraction's own passes are not held here: its ``BombTracker`` applies the
        limits the ``extract_all`` call was given.
        """
        limits = self._ratio_limits()
        if limits.max_ratio is None:
            return
        tally = self._read_ratio_tally
        key = counted_as._member_id
        assert key is not None, counted_as.name
        stream_bytes = member.size is not None and self._member_data_is_stream_bytes(
            member
        )
        if stream_bytes and member._member_id == self._size_unvouched:
            # The member a damaged listing ended at can record more bytes than it has
            # (``_end_walk``), so it is not counted at its size.
            if counted_as is member:
                # Its own bytes need no guard, as below, and a guard would judge them
                # against the sizes counted for the other members, which a well
                # compressed archive alone puts past the ratio. The total leaves out
                # what is read of it: no more than the archive stream holds.
                return
            # A link to it gets the guard, which counts what the link's read returns.
            stream_bytes = False
        if stream_bytes:
            assert member.size is not None
            # Its output is its own bytes of the archive stream, so neither rule can
            # refuse it here: its ratio is 1:1, and the archive stream's decode is held
            # by the outer ratio guard where it is compressed. It still counts toward
            # the archive-wide total, in full, for the members a guard does judge.
            total = tally.advance(key, member.size)
            if counted_as is not member:
                # A link to it: its bytes are handed out again, past what the archive
                # stream decodes, so no other guard sees them. Judged here, at its
                # size, before any of it is read.
                from archivey.internal.bomb_tracker import refuse_past_archive_ratio

                refuse_past_archive_ratio(
                    total,
                    limits=limits,
                    static_size=self._trusted_source_size(),
                    consumed=self._live_consumed(),
                    counted="member data read",
                    member_name=counted_as.name,
                    owner=self._nest.refusal_stamp,
                )
            self._nest.report_pass(total)
            return
        if stream is None:
            return
        # Imported here, as in ``_open_outer_codec_stream``.
        from archivey.internal.bomb_tracker import MemberRatioCheck

        stream._hold_ratio(
            MemberRatioCheck(
                limits=limits,
                member=member,
                tally_key=key,
                member_name=counted_as.name,
                tally=tally,
                static_size=self._trusted_source_size(),
                consumed=self._live_consumed(),
                nest=self._nest,
            )
        )

    def _member_data_is_stream_bytes(self, member: ArchiveMember) -> bool:
        """Whether ``member``'s data is a run of the archive stream's own bytes, as a
        TAR member's is: the whole archive is compressed or not, never one member.

        Such a member's output never passes its size in the stream, so
        :meth:`_hold_to_ratio` builds no guard for it and counts its recorded ``size``
        toward the archive-wide total instead; a member with no recorded size is held
        whatever this says. The last member of a listing that ended on damage can record
        more bytes than it has, so it is not counted, and a link to it is held.
        ``False`` here: a format whose members are each compressed (or expand, as a
        sparse member's holes do) is held. TAR answers ``True`` for a member with no
        holes, and a sequential plugin (CPIO, ar) for one whose span names stored bytes.
        ISO does not: two of its files can name the same extent, so its stored bytes can
        be read out more than once, which a guard judges.
        """
        return False

    # --- Measurement counters and source read hints -----------------------------------

    def _track_decompressed(
        self, stream: BinaryIO, *, draw_budget: bool = True, listing: bool = True
    ) -> BinaryIO:
        """Wrap ``stream`` to count decoded/output bytes when measurement is on, and to
        draw them from the reader's nest account (``_nest``).

        Backends call this on the stream that *is* the decompressor (or stored-data)
        output: member streams for ZIP/TAR/single-file, folder/solid-block streams for
        solid 7z/RAR.

        ``draw_budget=False`` counts without drawing, for member data a decode stage
        below already draws (:meth:`_budget_drawn`): a compressed TAR's members, whose
        archive stream draws every byte it decodes, skipped members and headers too, a
        format adapter's compressed layer, a streaming ZIP's codec members.
        ``listing=False`` draws the nest account only, for an inner archive's member
        data (``ReaderContext.open_nested``), whose decode stages charge the listing
        already (``ListingDecodeCount``'s parent).
        """
        counter = self._decompressed_counter
        if counter is not None:
            stream = OutputCountingStream(stream, counter)
        if draw_budget:
            # Opened for listing work (a link target the listing reads): that work
            # counts toward the listing's cap too.
            count = self._listing_decode if listing else None
            stream = self._budget_drawn(
                stream, stage=count is not None and count.room() is not None
            )
        return stream

    def _budget_drawn(self, stream: BinaryIO, *, stage: bool = False) -> BinaryIO:
        """``stream``, drawing every byte it delivers from the reader's
        nest account (:class:`~archivey.internal.nesting.NestDraws`).

        Put on a decode stage, it draws what the decoder produces whoever reads it: a
        member's reads, and the bytes of members skipped on the way to another.
        ``stage=True`` is for a stream listing work decodes (a compressed archive's
        own stream, a ``decompress()`` layer, a stream opened during
        :meth:`_listing_work`): it also draws from ``ListingLimits.max_decoded_bytes``
        (``_stage_draws``), which counts only while listing work runs, so a caller's
        own reads between walk steps do not count.
        """
        budget = self._stage_draws if stage else self._nest
        if budget is None or (
            isinstance(budget, NestDraws) and budget.max_decoded_bytes is None
        ):
            # No byte cap to judge: the nest's members and ratio draw elsewhere, and
            # a layer that only counts would cost every read.
            return stream
        # Imported here, as the other wrappers built only on request.
        from archivey.internal.streams.counting import BudgetDrawStream

        if isinstance(stream, ArchiveStreamImpl):
            # A codec's own handle stays one, so the member's handle collapses it
            # and takes over its checks; the draw goes on its inner stream.
            stream._hold_inner(lambda inner: BudgetDrawStream(inner, budget))
            return stream
        return BudgetDrawStream(stream, budget)

    @contextlib.contextmanager
    def _listing_work(self) -> Generator[None]:
        """Count what the reader decodes in this block, on this thread, toward
        ``ListingLimits.max_decoded_bytes``, and what it emits in the listing's
        diagnostics (``_listing_scope``): listing work the caller does not control, as
        a walk step's is (``_pull_members_locked``)."""
        with self._diagnostics_collector.inside(self._listing_scope):
            listing_decode = self._listing_decode
            if listing_decode is None:
                yield
                return
            entered = listing_decode.enter()
            try:
                yield
            finally:
                listing_decode.leave(entered)

    def _seek_handle_wrapper(self) -> Callable[[BinaryIO], BinaryIO] | None:
        """Return a ``SharedSource(wrap_handle=…)`` callback when measurement is on."""
        counter = self._seek_counter
        if counter is None:
            return None
        return lambda handle: SeekCountingStream(handle, counter)

    def _will_read(self, start: int, end: int) -> None:
        """Tell the source that ``[start, end)`` of it is read next.

        Offsets are the source's own. Only a remote source acts on it, by fetching the
        span in one request, up to the maximum fetch (``ArchiveSource.will_read``); it
        never changes what a read returns.
        """
        source = self._source
        if source is not None:
            source.will_read(start, end)

    def _track_source_seeks(self, source: BinaryIO) -> BinaryIO:
        """Wrap the source to count seeks when measurement is on; identity otherwise.

        The counter owns and closes what it is given. So pass it the reader's own
        :class:`ArchiveSource` (which the reader closes anyway, and which never closes
        the caller's object) or a non-owning view over it, never a borrowed stream
        directly. The single-file reader's metadata probes wrap a view for this reason.
        """
        counter = self._seek_counter
        if counter is None:
            return source
        return SeekCountingStream(source, counter)

    def _buffered_forward_source(
        self, source: ArchiveSource, buffer_size: int
    ) -> ReadAheadStream:
        """The buffer a streaming walk reads an uncompressed archive through, front to
        back from where ``source`` is. It does not own ``source``.

        A source error raises from the read that meets it and loses no bytes: that read
        can be made again.
        """
        if not source.seekable():
            # Each fill takes what has arrived, not a full buffer, so a short archive on
            # a pipe whose writer keeps it open opens at once.
            return ReadAheadStream(
                cast("BinaryIO", source.arrived_view()),
                buffer_size,
                fill_arrived=True,
                holds_errors=False,
            )
        # A view goes back to its own place after a read that raised.
        return ReadAheadStream(
            SharedView(self._track_source_seeks(source), lock=nullcontext()),
            buffer_size,
            # No ``rewind_oversize``: a pass reads each byte of its source once, which
            # on a remote one is a range request saved per large member.
            holds_errors=False,
        )

    @property
    def bytes_decompressed(self) -> int:
        """Total decoded/output bytes counted while measurement was enabled, else 0.

        Distinct from :attr:`compressed_bytes_consumed` (compressed *input* pressure for
        the live ratio guard). Internal / harness-facing.
        """
        c = self._decompressed_counter
        return c.total if c is not None else 0

    @property
    def source_seek_count(self) -> int:
        """Number of ``seek`` calls on the instrumented archive source, else 0."""
        c = self._seek_counter
        return c.count if c is not None else 0

    def io_stats(self) -> IoStats | None:
        """Return I/O counters if measurement is enabled, else ``None``.

        Enable measurement with :func:`archivey.internal.measurement.enable_measurement`
        around the :func:`archivey.open_archive` call. Returns ``None`` when the reader
        was not opened inside an ``enable_measurement()`` context.
        """
        if not self._measure:
            return None
        consumed = self._live_consumed()
        ranges = self._source.remote_sources if self._source is not None else ()
        return IoStats(
            bytes_decompressed=self.bytes_decompressed,
            compressed_bytes_consumed=consumed() if consumed is not None else None,
            source_seek_count=self.source_seek_count,
            remote_requests=sum(r.fetch_count for r in ranges) if ranges else None,
            remote_bytes_fetched=(
                sum(r.bytes_fetched for r in ranges) if ranges else None
            ),
            remote_size=sum(r.size for r in ranges) if ranges else None,
        )

    # --- Building member streams ------------------------------------------------------

    def _wrap_member_stream(
        self,
        member_name: str | None,
        open_fn: Callable[[], BinaryIO | MemberStreamParts],
        *,
        size: int | None = None,
        track_output: bool = True,
        seekable: bool | None = None,
        expected_hashes: Mapping[HashAlgorithm, bytes] | None = None,
        expected_size: int | None = None,
        digest_transforms: Mapping[HashAlgorithm, Callable[[bytes], bytes]]
        | None = None,
        verify_member: ArchiveMember | None = None,
        end_check: Callable[[int], None] | None = None,
        fill_size: bool = False,
        rewind_warning: RewindWarning | None = None,
        translate: ExceptionTranslator | None = None,
        checks_content: bool = False,
        custom_digests: CustomDigests | None = None,
        bounded: bool = False,
        on_error: ErrorStamp | None = None,
    ) -> ArchiveStreamImpl:
        """A member stream that calls ``open_fn`` on its first read: one
        ``ArchiveStream``, whose read/seek errors route through the backend's
        translator and are stamped with format/archive/member context.
        ``on_error`` is then given each ``ArchiveyError`` the stream raises.

        The arguments are :meth:`_member_parts`'s, and ``seekable`` defaults to
        declared. If ``open_fn`` returns ``MemberStreamParts`` (from ``_open_member``),
        the handle takes them over (:meth:`ArchiveStreamImpl._adopt`); if it returns an
        ``ArchiveStream``, :meth:`ArchiveStreamImpl._ensure_open` collapses the nesting.
        Either way callers never see a double wrapper. With ``track_output``, a bytes
        stream ``open_fn`` returns is counted; parts pass through, as they count their
        own. Pass ``track_output=False`` when it returns an ``ArchiveStream``. A never-opened handle
        skips verify on close, so solid unread members stay cheap.

        A stream already open is served by ``_member_stream(_member_parts(...))``.
        :meth:`_lazy_member_stream` builds the option-free case itself: keep its
        ``ArchiveStreamImpl(...)`` call in step with the one here.
        """
        if track_output:

            def tracked_open(
                raw_open: Callable[[], BinaryIO | MemberStreamParts] = open_fn,
            ) -> BinaryIO | MemberStreamParts:
                opened = raw_open()
                if isinstance(opened, MemberStreamParts):
                    # ``_member_parts`` already counted these bytes.
                    return opened
                return self._track_decompressed(opened)

            use_open: Callable[[], BinaryIO | MemberStreamParts] = tracked_open
        else:
            use_open = open_fn

        def stamp(exc: ArchiveyError) -> None:
            self._stamp_error_context(exc, member_name)
            if on_error is not None:
                on_error(exc)

        return ArchiveStreamImpl(
            use_open,
            translate=(
                self._translate_exception
                if translate is None
                else compose_translators(translate, self._translate_exception)
            ),
            stamp=stamp,
            lazy=True,
            seekable=(self._seek_declared() if seekable is None else seekable),
            size=size,
            collector=self._diagnostics_collector,
            expected_hashes=expected_hashes,
            expected_size=expected_size,
            digest_transforms=digest_transforms,
            verify_member=verify_member,
            end_check=end_check,
            fill_size=fill_size,
            archive_name=self._archive_name,
            rewind_warning=rewind_warning,
            member_name=member_name,
            checks_content=checks_content,
            custom_digests=custom_digests,
            bounded=bounded,
        )

    def _apply_recovery_level(self, stream: ArchiveStreamImpl) -> None:
        """Set a member handle given to the caller (``open()``, ``stream_members()``)
        to the caller's ``recover_partial_data`` level where the handle, not the codec
        under it, carries it out: ``ALL`` returns the bytes of a read whose check fails
        (``ArchiveStreamImpl.return_failed_chunks``). Archivey's own reads of member
        data (a link target) keep withholding them, since they read once and stop."""
        if self._config.recover_partial_data is PartialDataRecovery.ALL:
            stream.return_failed_chunks()

    def _member_parts(
        self,
        inner: BinaryIO,
        member_name: str | None,
        *,
        size: int | None = None,
        track_output: bool = True,
        seekable: bool | None = None,
        expected_hashes: Mapping[HashAlgorithm, bytes] | None = None,
        expected_size: int | None = None,
        digest_transforms: Mapping[HashAlgorithm, Callable[[bytes], bytes]]
        | None = None,
        verify_member: ArchiveMember | None = None,
        end_check: Callable[[int], None] | None = None,
        fill_size: bool = False,
        rewind_warning: RewindWarning | None = None,
        translate: ExceptionTranslator | None = None,
        checks_content: bool = False,
        custom_digests: CustomDigests | None = None,
        bounded: bool = False,
        draw_budget: bool = True,
        digest_error: Callable[[CorruptionError], ArchiveyError] | None = None,
    ) -> MemberStreamParts:
        """A raw member stream and how to serve it: what ``_open_member`` returns.

        The handle that serves it (``_member_stream``, or a lazy handle that adopts it)
        routes read/seek errors through the backend's translator and stamps them with
        format/archive/member context, so a decode error surfaces as a stamped
        ``ArchiveyError`` rather than a raw codec exception. ``size`` is the handle's
        decompressed length (the fsspec-style ``size``), for cheap nested-archive
        source sizing.

        ``checks_content`` says that ``inner`` checks every byte against a checksum of
        its own when read from the start to the end, and raises on a mismatch (a
        plugin's ``MemberData.checked``): such a read counts as ``CHECKSUM``.
        ``custom_digests`` are digests whose hasher the caller supplies (a plugin's
        ``MemberData.digests``), checked as ``expected_hashes`` are. ``bounded`` says
        ``inner`` never returns a byte past ``expected_size`` (a plugin's
        ``MemberData.bounded``): the read past the end that looks for one is skipped.

        Seekability is gated by ``MemberStreams.SEEKABLE``: without it the handle reports
        non-seekable even when ``inner`` could seek. Pass ``seekable=`` to override the
        default, declared ∧ ``is_seekable(inner)``. A lazy handle that adopts the parts
        keeps its own (declared).

        When measurement is on and ``track_output`` is true (the default), decoded bytes
        delivered through the handle are added to :attr:`bytes_decompressed`. Solid
        backends that already count at the folder/block decode layer pass
        ``track_output=False`` to avoid double-counting.

        Pass ``expected_hashes`` / ``expected_size`` to fuse container digest and
        length verification into the handle (no separate ``VerifyingStream`` layer).

        For a member with no ``expected_size``, ``end_check`` is called with its
        length when a read reaches its end, before the digest verdict, and raises to
        refuse it. ``fill_size=True`` with ``verify_member`` gives
        ``verify_member.size`` that length: once the digests match, or, with no
        digest to check, once a read from the start that skips no byte reaches the
        end cleanly (``MemberVerifier``). It is the late size of a member whose format
        records none, or records one that cannot be trusted (a macOS ZIP's size
        modulo 2³²).

        ``draw_budget=False`` leaves the reader's nest account to a decode
        stage below ``inner`` that draws every byte it produces (``_budget_drawn``),
        so the member's bytes are not drawn twice.

        ``translate`` is the translator of a codec ``inner`` was opened with
        (:func:`~archivey.internal.streams.codecs.registry.open_codec_raw`). It is asked
        before the backend's, as it would be had ``inner`` been the codec's own
        ``ArchiveStream`` collapsed into this one.
        """
        if track_output:
            inner = self._track_decompressed(inner, draw_budget=draw_budget)
        if seekable is None and (
            # A nested ``ArchiveStream`` is asked now, as its own declaration counts.
            # Any other stream is asked on first use, if ever: a lazy handle that
            # adopts the parts never asks.
            not self._seek_declared() or isinstance(inner, ArchiveStreamImpl)
        ):
            seekable = self._seek_declared() and is_seekable(inner)
        # Positional: this runs once per member, and keywords cost more than the
        # build itself (19 fields: about 0.9 us by keyword, 0.3 us positional, on
        # CPython 3.13). The names match the parameters, in order.
        return MemberStreamParts(
            inner,
            member_name,
            self._stamp_error_context,
            translate,
            seekable,
            size,
            rewind_warning,
            checks_content,
            self._diagnostics_collector,
            self._archive_name,
            expected_hashes,
            expected_size,
            digest_transforms,
            verify_member,
            end_check,
            fill_size,
            custom_digests,
            bounded,
            digest_error,
        )

    def _member_stream(self, parts: MemberStreamParts) -> ArchiveStreamImpl:
        """The handle that serves ``parts``, open on their stream.

        The handle owns the stream from here. If building it raises (a digest the
        verifier refuses under a ``RAISE`` policy), the stream is closed.
        """
        stamp = parts.stamp
        member_name = parts.member_name
        translate = parts.translate
        try:
            stream = ArchiveStreamImpl(
                # ``seekable=None``: settled on first use
                # (``ArchiveStreamImpl._seek_allowed``).
                _Opened(parts.inner, settle_seekable=parts.seekable is None),
                translate=(
                    self._translate_exception
                    if translate is None
                    else compose_translators(translate, self._translate_exception)
                ),
                stamp=lambda exc: stamp(exc, member_name),
                seekable=bool(parts.seekable),
                size=parts.size,
                collector=parts.collector,
                expected_hashes=parts.expected_hashes,
                expected_size=parts.expected_size,
                digest_transforms=parts.digest_transforms,
                verify_member=parts.verify_member,
                end_check=parts.end_check,
                fill_size=parts.fill_size,
                archive_name=parts.archive_name,
                rewind_warning=parts.rewind_warning,
                member_name=member_name,
                checks_content=parts.checks_content,
                custom_digests=parts.custom_digests,
                bounded=parts.bounded,
                digest_error=parts.digest_error,
            )
        except BaseException:
            with contextlib.suppress(Exception):
                parts.inner.close()
            raise
        stream._failed_hook = parts.return_failed
        return stream

    def _open_member_handle(self, member: ArchiveMember) -> ArchiveStreamImpl:
        """``_open_member`` as an open handle, for code that reads the member itself."""
        self._check_member_method(member)
        return self._member_stream(self._open_member(member))

    # --- Publishing the listing: empty-archive checks, link finalization --------------

    def _record_once(self, key: int | None, work: Callable[[], _T]) -> _T:
        """Run ``work``, which a later call repeats when it raises, so that what it
        emits is counted, attached and called back once.

        For the listing work that follows the walk: one member's data-stored link
        target (``key`` is its id), the empty-listing report (``None``) and the report
        of a by-name lookup in a damaged listing (``_FOUND_IN_DAMAGE_KEY``). A policy
        that raises there refuses every later call too, from the log (the rule of
        ``DiagnosticCollector.replaying``, as in ``_pull_replayable`` for the walk).
        An exception out of the caller's own callback is kept and raised by every later
        call, without the work, as ``_abandon_walk`` keeps one: a replay would not raise
        it. It is the caller's own instance, so its traceback holds that call's frames
        until the reader is freed (``streams/kept_errors.py``). A password
        provider's exception is not kept, so the next call asks again.

        Called under the walk lock. ``work`` must not come back here with the same key.
        """
        kept = self._refused_emits.pop(key, None) or EmitLog()
        if isinstance(kept, KeptError):
            self._refused_emits[key] = kept
            kept.raise_again()
        log = kept
        try:
            return self._diagnostics_collector.call_replaying(log, work)
        except BaseException as exc:
            if isinstance(exc, CallerStop) and not isinstance(exc, ProviderStop):
                self._refused_emits[key] = KeptError.of(exc)
            elif log.cases:
                self._refused_emits[key] = log
            raise

    def _emit_empty_listing_diagnostics(self) -> None:
        """Report a clean, zero-member listing, and an unconfirmed format behind it.

        Not an error: a legitimately empty tar is 10240 zero bytes, byte-identical to a
        zero-filled garbage file of the same length, so no predicate over the bytes can
        separate them and any "zero members is a problem" rule would reject a file
        ``tar(1)`` itself produces. Saying "this archive is empty" is the true thing;
        "this file is probably garbage" would be a guess.

        The format codes narrow that: they fire only when the format was never confirmed
        against the bytes. Both run only on an empty listing, so a normal archive pays
        nothing.
        """
        format_name = self._format.display_name
        self._diagnostics_collector.emit(
            code=DiagnosticCode.EMPTY_ARCHIVE,
            message=f"Archive listed no members ({format_name})",
            context=EmptyArchiveContext(
                archive_name=self._archive_name, format=format_name
            ),
        )

        provenance = self._format_provenance
        if provenance is None:
            return

        if provenance.chosen_by == "extension":
            # Detection fell through to the filename because magic, the content probes
            # and far magic all declined — the same answer detect_format gives when it
            # refuses the bytes. No rescan is needed to know the format is unconfirmed.
            self._emit_listed_empty_unconfirmed("extension", None)
            return

        if provenance.chosen_by != "argument" or provenance.source is None:
            # "content"/"directory": the bytes agreed. A stream argument records no
            # source, rather than seeking a live source back to its origin.
            return

        from archivey.exceptions import ArchiveyError as _ArchiveyError
        from archivey.internal.detection import detect_format, probe_config

        try:
            # The detection settings only: see probe_config for why not the caller's
            # config.
            detected = detect_format(
                provenance.source, config=probe_config(self._config)
            ).format
        except (_ArchiveyError, OSError, ValueError):
            # Detection refuses these bytes outright — or cannot read them at all.
            #
            # OSError is not hypothetical: this is the only place that reopens the
            # archive **by name**, and the reader is otherwise immune to the path
            # changing under it because it holds an open handle. Without this arm a
            # deleted/unreadable path turned a *successful* empty listing into
            # FileNotFoundError, so a diagnostic decided whether listing worked. A
            # probe that exists to add an advisory must never do that.
            detected = None
        if detected is self._format:
            return
        self._emit_listed_empty_unconfirmed(
            "argument", detected.display_name if detected is not None else None
        )

    def _emit_listed_empty_unconfirmed(
        self,
        chosen_by: Literal["argument", "extension"],
        detected_format: str | None,
    ) -> None:
        """Report an empty listing under a format the bytes never confirmed: one the
        caller's ``format=`` (``"argument"``) or the file extension chose.
        ``detected_format`` is what content detection names instead, or ``None`` when it
        refuses the bytes or cannot read them. An extension pick passes ``None`` without
        running detection again: detection had already declined the bytes."""
        format_name = self._format.display_name
        detected_text = detected_format or "nothing (detection refuses these bytes)"
        self._diagnostics_collector.emit(
            code=DiagnosticCode.EXPLICIT_FORMAT_LISTED_EMPTY
            if chosen_by == "argument"
            else DiagnosticCode.EXTENSION_FORMAT_UNCONFIRMED,
            message=f"Listed no members as {format_name}, which was chosen by "
            f"{chosen_by} and not confirmed by the archive's bytes; "
            f"content detection reports {detected_text}",
            context=self._unconfirmed_context(chosen_by, detected_format),
        )

    def _unconfirmed_context(
        self,
        chosen_by: Literal["argument", "extension", "content_probe"],
        detected_format: str | None,
    ) -> UnconfirmedFormatContext:
        return unconfirmed_context(
            self._format, self._archive_name, chosen_by, detected_format
        )

    def _finalize_and_publish(
        self, error: ArchiveyError | None, *, child_scope: bool
    ) -> _Materialized:
        """Resolve the walk's links, then publish it as the report.

        The running totals are re-checked first: a target read on request
        (``_read_link_target_on_request``) is weighed without enforcing, and a listing
        over the limits is never published.

        ``child_scope`` makes the link-target reads a private child scope of the active
        operation, exempt from the live-stream gate: true for random-access
        materialization, false when a forward pass finalizes.
        """
        self._listing_tracker.assert_within_limits()
        # Under the walk lock: a pass cursor beside it links the members it yields.
        # Link targets read to finish the listing count toward its decode cap.
        with self._walk_lock, self._listing_work():
            self._finalize_links(error=error, child_scope=child_scope)
            return self._publish_materialized(error=error)

    def _publish_materialized(self, *, error: ArchiveyError | None) -> _Materialized:
        """Settle the walk's members and publish them as the reader's listing.

        ``error`` is the damage the walk ended on, kept on the report. Runs under the
        walk lock, after the links are resolved (:meth:`_finalize_and_publish`).
        """
        members = self._listed
        # Links are resolved to members now, and is_current was stamped when the walk
        # ended, so nothing changes these members from here. Not when the walk ends: a
        # peek can end it long before a pass resolves its links. A walk that ended on
        # damage did not reach the archive's end: what it lost (a later member of the
        # same name, a pipe ZIP's directory) could have changed them, so they stay
        # provisional. A size a streaming pass left unread stays unknown, and so does
        # its member: the end of the pass stops the read, it does not count the bytes.
        if error is None:
            _settle_listing(members)
        if error is not None:
            self._stamp_error_context(error)
        elif not members:
            # Emitted before the snapshot below so it appears on the published report.
            self._record_once(None, self._emit_empty_listing_diagnostics)
        holder = _Materialized(
            report=MemberListReport(
                members=tuple(members),
                error=error,
                diagnostics=self._diagnostics_collector.snapshot(),
            ),
        )
        self._materialized = holder
        return holder

    def _finalize_links(
        self,
        *,
        error: ArchiveyError | None,
        child_scope: bool,
    ) -> None:
        """Resolve hardlink/symlink targets with one double-fault policy.

        An error in ``UNREADABLE_LINK_TARGET_ERRORS`` (damage, an undecodable method, a
        missing optional library, a system resource shortage) reading one link's
        target leaves that link targetless and reported
        (``_report_unreadable_link_target``), and the others resolve. Past that, when
        ``error is not None`` (incomplete listing / terminal pass damage), a secondary
        ``CorruptionError`` is swallowed so the recovered prefix stays publishable.
        When ``error is None`` (clean EOF / complete listing), it propagates.

        Eager materialization uses a child scope + internal-open exemption for
        link-data reads; a streaming pass's finalization does not open a child scope.
        ``is_current`` is not stamped here: the walk stamps it once, when it ends
        (``_end_walk``), and link resolution never reads it.

        Targets stored as member data are read here only under
        ``ArchiveyConfig.read_link_targets``. With it off this is listing, or a pass
        advancing, and neither reads member data on its own: the target stays unset,
        nothing is emitted, and ``_link_target_resolved`` stays unset too, so a read the
        caller asks for later (``extract_all``, ``open()``) is not swallowed by the memo.
        The targets a header carries were set while the member was typed, so they need
        no read and are resolved to members below either way.

        A target read from member data here was still ``None`` when the member was
        registered, so registration weighed it as nothing. It is added to the listing
        tracker as it arrives, with the limits enforced, so ``max_metadata_bytes``
        covers every target the published list will carry.
        """
        members = self._listed
        if not any(member.is_link for member in members):
            return
        read_targets = self._config.read_link_targets

        def _read_target(member: ArchiveMember) -> bool:
            """Read one link's target; ``False`` when it was reported unreadable."""
            try:
                self._resolve_link_target(member)
            except UNREADABLE_LINK_TARGET_ERRORS as exc:
                if from_source_callback(exc):
                    raise
                self._report_unreadable_link_target(member, exc)
                return False
            return True

        def _resolve() -> None:
            if read_targets:
                unread = [
                    member
                    for member in members
                    if member.is_link
                    and member.link_target is None
                    and not member._link_target_resolved
                    # A pass that read it first has reported it already.
                    and not member._link_target_unreadable
                ]
                if unread:
                    self._prepare_link_target_reads(unread)
                for member in unread:
                    was_unread = member._link_target_unread
                    try:
                        readable = self._record_once(
                            member._member_id, partial(_read_target, member)
                        )
                        if readable and member.link_target is not None:
                            self._listing_tracker.account_link_target(
                                member.link_target
                            )
                    except BaseException:
                        # The read set the target, and then the weighing refused it. (A
                        # report that raises clears the target itself, in
                        # `_resolve_link_target_locked`.) Not counted, so not kept: a
                        # member left holding the target would drop out of `unread` on
                        # the next call and be published uncounted. Put it back as it
                        # was, so a retry reads it and raises again.
                        if member.link_target is not None:
                            member.link_target = None
                            member._link_target_resolved = False
                            member._link_target_unread = was_unread
                        raise
            # One memo per finalize: every link on a walked chain shares its terminal,
            # so a chain of N links costs O(N) rather than a fresh walk per member.
            terminals: dict[int, ArchiveMember | None] = {}
            for member in members:
                if member.is_link and member.link_target:
                    self._resolve_link(member, terminals)

        try:
            if child_scope:
                # Also wraps ``_internal_member_opens()`` (live-stream gate exemption) —
                # the two always travel together for eager link-data reads.
                # Link-data reads are a private child scope under an active pass when one
                # exists; otherwise they only need the live-stream gate exemption.
                child = self._state.enter_child_scope("link_reads")
                try:
                    with self._internal_member_opens():
                        _resolve()
                finally:
                    if child is not None:
                        self._state.release_child(child)
            else:
                _resolve()
        except CorruptionError as exc:
            # After damage, a link the damage left unresolvable is a secondary fault;
            # a caller's own stop (a link diagnostic's delivery raised it) is not.
            if error is None or from_source_callback(exc):
                raise

    def _report_unreadable_link_target(
        self,
        member: ArchiveMember,
        exc: ArchiveyError,
        *,
        member_id: int | None = None,
    ) -> None:
        """Leave a link whose target data cannot be read listed, targetless, and reported.

        ``exc`` is one of ``UNREADABLE_LINK_TARGET_ERRORS``. One member's data says
        nothing about the others, and a listing that raised would take every other
        member with it. So the link stays in the list with ``link_target`` unset and
        ``SYMLINK_TARGET_UNAVAILABLE`` says why: ``reason="target_data_damaged"`` for
        damage, ``"target_data_unsupported"`` for a method or variant this reader does
        not decode, ``"package_not_installed"`` for a missing optional library,
        ``"resource_unavailable"`` for a system that did not give the read a descriptor,
        memory or process slot (nothing about the archive; a retry may succeed). A strict
        policy still refuses the archive, since the code is an integrity one. The memo
        stays unset, so opening or extracting the link reads the target again and
        raises the error itself. ``_link_target_unreadable`` marks it reported, so link
        finalization after a ``stream_members()`` pass that read it first does not
        report it twice.
        """
        if isinstance(exc, CorruptionError):
            reason = "target_data_damaged"
        elif isinstance(exc, PackageNotInstalledError):
            reason = "package_not_installed"
        elif isinstance(exc, ResourceUnavailableError):
            reason = "resource_unavailable"
        else:
            reason = "target_data_unsupported"
        self._emit_link_target_unavailable(
            member,
            reason=reason,
            message=(
                f"The symlink target of {quoted(member.name)} could not be read: "
                f"{raw_message_of(exc).rstrip('.')}. Leaving link_target unset."
            ),
            # The archive does carry the target; reading it failed. Extraction fails
            # this member rather than dropping it under a status that reads as success.
            target_in_archive=True,
            member_id=member_id,
        )
        # After the emit: if a strict policy raises there, so does the next look.
        member._link_target_unreadable = True

    def _prepare_link_target_reads(self, members: list[ArchiveMember]) -> None:
        """Hook: ``members`` are about to have their data-stored targets read.

        Called by link finalization with every link it is about to read, before the
        first read, so a backend whose link data sits inside a shared decode (a 7z
        solid folder) can read them in one sweep instead of one decode per link. The
        base does nothing.
        """
        return

    # --- The member walk -------------------------------------------------------------
    #
    # One ``_iter_members()`` walk per reader, owned here. Everything reads ``_listed``
    # by position and pulls the next member when it reaches the end of what has been
    # walked: the index-only peek, materialization, the streaming pass, and a backend's
    # own data pass. A member is stamped, checked and counted once, when it is pulled.

    def _pull_member(self) -> ArchiveMember | None:
        """Pull the next member from the walk, or ``None`` once the walk has ended.

        Registers the member (id stamp, presentation checks, listing accounting with
        the limits enforced), indexes its name and appends it to ``_listed``. A member
        that crosses a limit raises ``ResourceLimitError`` here, before it is listed.

        The walk ends when the backend's generator is exhausted or raises terminal
        archive damage (``CorruptionError`` / ``TruncatedError``); the damage is kept in
        ``_walk_error`` and the prefix stays listed. Any other failure is
        ``_abandon_walk``'s: discarded in random access, where no member has been handed
        out yet, and poisoned in streaming, where the prefix already has.
        """
        with self._walk_lock:
            return self._pull_members_locked(1)

    def _pull_members_locked(self, count: int) -> ArchiveMember | None:
        """Pull ``count`` members (at least one), or fewer when the walk ends, as
        ``_pull_member`` describes, and return the last one pulled, or ``None`` once the
        walk has ended. A run (``_iter_members``) that passes ``count`` is taken whole.
        One hook call, one guard and one ``try`` cover them all: draining a listing of
        many small members pulls each one through this loop, not through a call each.
        Called under
        ``_walk_lock``."""
        assert count >= 1, count
        if self._walk_stop is not None:
            # Before the next check: the stop can come as the walk ends.
            self._walk_stop.raise_again()
        if self._walk_done:
            return None
        if self._walk_failure is not None:
            if self._walk_failure_unraised:
                self._walk_failure_unraised = False
                raise self._walk_failure
            failure = as_raised_to_caller(self._walk_failure)
            raise ReadError(
                "The archive scan previously failed "
                f"({type(failure).__name__}); the member list is incomplete "
                "and cannot be resumed. Reopen the archive to retry."
            ) from failure
        if self._walk_pulling:
            # A diagnostic callback fired while the backend was typing a member, and it
            # called back into this reader for a listing. The generator is suspended
            # mid-``next``; pulling again would raise "generator already executing".
            raise ArchiveyUsageError(
                "Reader re-entered while it is listing its members on this same "
                "thread (e.g. from a diagnostic callback). Callbacks must not call "
                "back into the reader that triggered them."
            )
        self._walk_pulling = True
        # What the walk decodes from here to the end of the step counts toward the
        # listing's cap, and what it emits is the listing's; a caller's reads between
        # steps are neither.
        listing_decode = self._listing_decode
        entered = listing_decode.enter() if listing_decode is not None else None
        scopes = self._diagnostics_collector.scope_stack()
        scopes.append(self._listing_scope)
        try:
            if self._walk is None:
                if listing_decode is not None:
                    listing_decode.start_pass()
                self._account_archive_comment()
                self._walk = self._iter_members()
            # Read once for the batch: only ``_end_walk`` and ``_abandon_walk`` drop
            # ``_walk`` while it is pulled, and the loop leaves right after either.
            # Teardown's ``_close_walk`` drops it too, but teardown never runs during
            # a pull: every caller holds a pass or worker token, and a running call
            # holds teardown back until it returns, a callback's close() included.
            walk = self._walk
            streaming = self._streaming
            member: ArchiveMember | None = None
            self._walk_run_length = count
            end = self._walk_position + count
            while (position := self._walk_position) < end:
                try:
                    if streaming:
                        # A streaming walk is never started over (``_abandon_walk``
                        # poisons it), so it has nothing to replay and keeps no log.
                        pulled = next(walk)
                    else:
                        pulled = self._pull_replayable(position)
                except StopIteration:
                    self._raise_source_change()
                    self._end_walk(None)
                    return None
                except CorruptionError as exc:
                    if from_source_callback(exc):
                        # The caller's own stop (a diagnostic's delivery raised it
                        # inside the walk): not damage that ends the listing, so it is
                        # neither stamped nor kept. The walk is abandoned below.
                        raise
                    self._raise_source_change(exc)
                    self._end_walk(exc)
                    return None
                run = pulled if isinstance(pulled, list) else (pulled,)
                member = run[-1]
                if len(run) > 1 and self._register_run(position, run):
                    continue
                for each in run:
                    self._register_member(position, each)
                    position += 1
                    self._walk_position = position
                    self._index_member_name(each)
                    self._listed.append(each)
            return member
        except BaseException as exc:
            # A source the caller closed is their mistake, whichever backend's walk
            # met it and whether or not that walk read through the error boundary
            # (``_raise_translated``): the same usage error as there, naming no member.
            closed = as_closed_source_error(exc, None)
            if closed is not None:
                # Set here too: a streaming walk keeps the error to raise it later.
                closed.__cause__ = exc
            self._abandon_walk(closed or exc)
            if isinstance(exc, Exception):
                self._raise_source_change(exc)
            if closed is not None:
                raise closed from exc
            raise
        finally:
            self._walk_pulling = False
            leave_scope(scopes, self._listing_scope)
            if listing_decode is not None:
                listing_decode.leave(entered)

    def _pull_replayable(self, position: int) -> ArchiveMember | list[ArchiveMember]:
        """Advance a random-access walk to ``position``, replaying what a failed one did.

        Each position's emits are logged while the backend types it. A walk started
        over after a discarded failure types it again, and a backend that builds fresh
        objects (ZIP, ISO, TAR) emits again: those replay from the log, including a
        position the failed walk was part way through, so each finding is recorded
        once. Once the backend has built the member, the log keeps only its codes: the
        object built first is the one kept, and it carries its attachments itself. A
        position that emitted nothing keeps no log. A run (:meth:`_iter_members`) comes
        back as the members already built for its positions, then the new ones. So until
        the walk ends it holds a code per emit, bounded by the listing limits like the
        member list, and a diagnostic only for the member being typed.
        """
        assert self._walk is not None
        log = self._walk_emits.get(position)
        fresh = log is None
        if log is None:
            # Most positions emit nothing, so their log is reused for the next one.
            log = self._spare_emit_log or EmitLog()
            self._spare_emit_log = None
            self._walk_emits[position] = log
        member = self._diagnostics_collector.call_replaying(log, self._walk.__next__)
        if not log.cases:
            del self._walk_emits[position]
            if fresh:
                # Nothing was recorded, so the log is as new: ``emit`` records a
                # detail or a raise only beside a case, and ``call_replaying`` has
                # dropped its reference to the log.
                assert log.details == [] and log.raised is None
                self._spare_emit_log = log
        else:
            log.settle()
        built = self._walk_built
        if isinstance(member, list):
            known = built[position : position + len(member)]
            built.extend(member[len(known) :])
            return known + member[len(known) :] if known else member
        if position < len(built):
            return built[position]
        built.append(member)
        return member

    def _raise_source_change(self, cause: BaseException | None = None) -> None:
        """Raise ``SourceChangedError`` when the remote object this reader reads has
        changed (``dev-docs/topics/remote-archives.md``), with ``cause`` as its cause.

        The walk ends here, in place of a clean end, an incomplete listing or another
        error. A backend handler built for damage (TAR's scan past the end-of-archive
        marker, a salvage path, a metadata probe) can take the change for damage and
        go on, and what it then reports describes no archive. The source raises the
        change again on every later read, so a later call raises it too.
        """
        source = self._source
        if source is None:
            return
        changed = source_change(source.remote_sources, cause)
        if changed is not None:
            self._stamp_error_context(changed)
            raise changed from cause

    def _end_walk(self, error: CorruptionError | None) -> None:
        """Record that the walk ended, and stamp last-entry-wins once, over what it listed.

        This is where ``is_current`` is stamped for duplicate names, whichever consumer
        ended the walk. On terminal damage it covers the recovered prefix the
        incomplete report holds: ``is_current`` defaults to ``True``, so an unstamped
        prefix would read every shadowed duplicate as current.
        """
        # First: an interrupt here leaves the walk unfinished, to be started over.
        _apply_last_entry_wins_is_current(self._listed_in_index_order())
        self._walk = None
        if error is not None:
            # Asked here, where the walk stopped: a later read can move the streams.
            self._stream_checks_unreached = tuple(
                (stream, codec)
                for stream, codec in self._streams_members_sit_in()
                if stream in STREAMS_WITH_CHECKSUM
                and not (codec is not None and ask_verification_proofs(codec).ended)
            )
            self._found_in_damage_streams = {}
            self._found_in_damage_waiting = {}
        if error is not None and self._listed:
            # The walk went past the data of every member but the last one it listed,
            # so only that one's recorded size can pass the bytes the archive has: a
            # cut, or a failed decode, inside its data. A read that began before this
            # counted it at that size (``_hold_to_ratio``), so that count is dropped.
            # Nothing is asked of a walk that ends cleanly.
            last = self._listed[-1]
            assert last._member_id is not None
            self._size_unvouched = last._member_id
            if last.size is not None and self._member_data_is_stream_bytes(last):
                # Only a count made at the recorded size: what a guard counted for
                # any other member is bytes that were read.
                self._read_ratio_tally.forget(last._member_id)
        try:
            if error is not None:
                # Its diagnostic can raise, for the policy or the caller's callback.
                self._stamp_error_context(error)
        finally:
            if error is not None:
                # Marked before the copy: ``_failed_at_end`` can hold this instance.
                error.__dict__[_LISTING_ERROR_OF] = self._archive_id
                raised, error = error, without_frames(error)
                drop_frames(raised)
                self._walk_error = error
            self._walk_built = []
            self._walk_emits = {}
            if self._MEMBER_LIST_UPFRONT:
                self._index_report = MemberListReport(
                    members=tuple(self._listed),
                    error=error,
                    diagnostics=self._diagnostics_collector.snapshot(),
                )
            # Last, in one store: what reads the walk's outcome without the walk lock
            # (``_built_report``) sees ``_walk_done`` only with the error, the
            # last-entry-wins stamps and the index report that go with it.
            self._walk_done = True

    def _listing_error(self) -> CorruptionError | None:
        """The damage the listing ended on, as a new copy for one raise or one report.
        ``None`` when the listing ended cleanly or has not ended.

        Never one copy for two uses: a raise adds its frames to the error, so an error
        the caller holds, raised again by a later call, would keep that call's frames
        alive, with any member stream they dropped."""
        if self._walk_error is None:
            return None
        return copy_to_raise(self._walk_error)

    def _is_listing_error(self, exc: BaseException) -> bool:
        """Whether ``exc`` is a :meth:`_listing_error` of this reader, not the fault of
        one member, nor another reader's."""
        return exc.__dict__.get(_LISTING_ERROR_OF) == self._archive_id

    def _raise_listing_error(self) -> None:
        """Raise a :meth:`_listing_error`, if the listing ended on damage."""
        error = self._listing_error()
        if error is not None:
            try:
                raise error
            finally:
                # This frame joins the error's traceback, so it must not hold it.
                del error

    def _judge_found_by_name(self, found: ArchiveMember) -> None:
        """Say what a listing that ended on damage means for a member found by name.

        Other damage ends the listing after the members it found, so a member found by
        name is read as it is. A failed checksum of the archive's compressed stream
        covers the members themselves, and nothing says which
        (``_verify_all_failures``): a name lookup that returned one would hand out bytes
        the check failed, with nothing said. That raises, as ``members()`` does;
        ``members_report()`` returns the members with the error, and a member from that
        report opens. Any other damage goes to :meth:`_found_in_damaged_listing`, for
        each stream that ``found``, a link on the way from it, or the member the chain
        ends at sits in (``_unreached_streams_a_name_reads_through``,
        ``_stream_holds_member``):
        a member outside a stream is read as it is."""
        if self._walk_error is None:
            return
        if isinstance(self._walk_error, StreamChecksumError):
            self._raise_listing_error()
        if not self._stream_checks_unreached:
            return
        unreached = self._stream_checks_unreached
        if len(self._found_in_damage_reported) == len(unreached):
            # Every report has gone through: nothing is left to say for any name.
            return
        for at in sorted(self._unreached_streams_a_name_reads_through(found)):
            if at in self._found_in_damage_reported:
                continue
            stream = unreached[at][0]
            with (
                self._diagnostics_collector.inside(self._listing_scope),
                self._walk_lock,
            ):
                if at not in self._found_in_damage_reported:
                    self._record_once(
                        _FOUND_IN_DAMAGE_KEY - at,
                        lambda stream=stream: self._found_in_damaged_listing(stream),
                    )
                    # After the report went through: a policy or a callback that
                    # raised there refuses every later lookup too (``_record_once``).
                    self._found_in_damage_reported.add(at)
            # The report ran the caller's callback, after the listing's own closed
            # check: one that closed the reader there cancels this lookup.
            self._state.check_open("a lookup by name")

    def _unreached_streams_holding(self, member: ArchiveMember) -> frozenset[int]:
        """The positions in ``_stream_checks_unreached`` of the streams ``member``
        sits in (``_stream_holds_member``)."""
        return frozenset(
            at
            for at, (_stream, codec) in enumerate(self._stream_checks_unreached)
            if self._stream_holds_member(codec, member)
        )

    def _unreached_streams_a_name_reads_through(
        self, found: ArchiveMember
    ) -> frozenset[int]:
        """The positions in ``_stream_checks_unreached`` of the streams that ``found``,
        a link its chain passes through, or the member the chain ends at sits in.

        A link's target text chooses which bytes a read by name returns, so a link in a
        stream whose check was not reached counts as much as the member read at the
        end: ``link_target_member`` alone names only that end. A cycle or a dead end
        stops the walk where it is; the read that follows raises for those.

        The answer for a chain is kept by member id (``_found_in_damage_streams``), for
        every member on it: a walk depends only on the node it is at, and the names it
        looks up are fixed once the listing has ended, as in :meth:`_resolve_link`. So
        a lookup follows each link of the archive once, however many lookups there are
        and however long the chain: a report that a policy refuses is made again on
        every lookup, and a chain outside every unreached stream is never reported, so
        neither can end the question by itself.

        A chain that stops at a link with no target is kept as well, with that link
        (``_found_in_damage_waiting``): most such links never get one (an empty or
        refused target), and a lookup then costs one check of the link. One whose
        target arrives later, read from member data, is followed from there on the
        next lookup, so no answer worked out without the target outlives it."""
        streams = self._chain_unreached_streams(found)
        end = found.link_target_member
        if end is not None:
            streams |= self._unreached_streams_holding(end)
        return streams

    def _chain_unreached_streams(self, found: ArchiveMember) -> frozenset[int]:
        """:meth:`_unreached_streams_a_name_reads_through` without the chain's recorded
        end: the streams of ``found`` and of each member its links lead to in turn."""
        kept = self._found_in_damage_streams
        waiting = self._found_in_damage_waiting
        if found._member_id is not None:
            known = kept.get(found._member_id)
            if known is not None:
                return known
        # Under the walk lock: a ``CONCURRENT`` reader's threads share what is kept.
        with self._walk_lock:
            path: list[ArchiveMember] = []
            # Beside ``path``: the streams of the members a step from that member
            # passed over, when it went straight to the link a kept answer waited on.
            passed: list[frozenset[int]] = []
            on_path: dict[int, int] = {}
            streams: frozenset[int] = frozenset()
            cycle_from: int | None = None
            # The link the chain stops at for want of a target. One stored as member
            # data may still get it on a later read, so the answer is kept with the
            # link (``_found_in_damage_waiting``) and holds while that has no target.
            waits_on: ArchiveMember | None = None
            current = found
            while True:
                member_id = current._member_id
                held = None
                if member_id is not None:
                    known = kept.get(member_id)
                    if known is not None:
                        streams = known
                        break
                    held = waiting.get(member_id)
                    if held is not None and not held[1].link_target:
                        streams, waits_on = held
                        break
                on_path[id(current)] = len(path)
                path.append(current)
                passed.append(frozenset())
                if held is not None and held[1] is not current:
                    # The link this answer waited on has its target now: what was
                    # kept still covers the way to it, and the walk goes on from it.
                    passed[-1] = held[0]
                    target = held[1]
                else:
                    if not current.is_link:
                        break
                    if not current.link_target:
                        waits_on = current
                        break
                    target = self._find_link_target(current)
                    if target is None:
                        break
                cycle_from = on_path.get(id(target))
                if cycle_from is not None:
                    break
                current = target
            if cycle_from is not None:
                # From any member of a cycle the walk passes every other one.
                for at in range(cycle_from, len(path)):
                    streams |= self._unreached_streams_holding(path[at]) | passed[at]
            for at in range(len(path) - 1, -1, -1):
                member = path[at]
                if cycle_from is None or at < cycle_from:
                    own = self._unreached_streams_holding(member) | passed[at]
                    if not own <= streams:
                        streams |= own
                if member._member_id is None:
                    continue
                if waits_on is None:
                    kept[member._member_id] = streams
                    waiting.pop(member._member_id, None)
                else:
                    waiting[member._member_id] = (streams, waits_on)
            return streams

    def _stream_holds_member(
        self, codec: BinaryIO | None, member: ArchiveMember
    ) -> bool:
        """Hook: whether ``member``'s data is read through the compressed stream that
        ``_streams_members_sit_in`` gave with ``codec``. Every member by default; a
        reader whose stream starts part-way through the archive says which."""
        return True

    # What a compressed stream is around, in ``_found_in_damaged_listing``'s report.
    _STREAM_HOLDS: ClassVar[str] = "archive"

    def _streams_members_sit_in(
        self,
    ) -> Iterable[tuple[StreamFormat, BinaryIO | None]]:
        """Hook: the compressed streams the listing walk decodes the members through
        (a ``.tar.gz``'s gzip stream), each with its codec stream, or ``None`` when
        the reader holds none to ask. A walk that ends on damage asks each whether it
        was read to its end (``_end_walk``). None by default."""
        return ()

    def _found_in_damaged_listing(self, stream: StreamFormat) -> None:
        """A member was found by name in a listing that ended on damage other than a
        failed stream checksum: report ``stream``, a compressed stream the member sits
        in whose check was never reached.

        A damaged byte of a compressed stream can decode to wrong bytes for a while
        before the decoder or the format's own header checks notice, so the members
        listed before the damage may hold them. A pass or ``members()`` raises the
        listing's error; a call that finds its member by name returns it, and this
        ``DIGEST_UNVERIFIABLE`` (reason ``"listing_ended_early"``) is what tells its
        caller (``STRICT`` refuses it).

        Only for a stream the walk had not read to its end when it stopped. Damage in
        the archive inside a whole stream (a cut TAR, compressed afterwards) ends the
        listing at or before the stream's end with the stream itself sound: where the
        walk reached that end, the stream's check ran and passed, and there is nothing
        to report. The listing error's type does not tell the two apart (both can be a
        ``TruncatedError``), so the codec stream is asked.

        Nothing for a codec that carries no checksum; the zstd, lz4 and xz ones are
        optional, so the message says "if it carries one". Called once per stream that
        the report goes through, under the walk lock (``_judge_found_by_name``)."""
        self._diagnostics_collector.emit(
            code=DiagnosticCode.DIGEST_UNVERIFIABLE,
            message=(
                f"The {stream.value} stream around this {self._STREAM_HOLDS} was "
                "not read to its end, because the listing ended on damage: the "
                "stream's checksum, if it carries one, was never reached, so "
                "damage to the members already read may go unseen."
            ),
            context=DigestContext(
                archive_name=self._archive_name,
                algorithm=f"{stream.value} stream checksum",
                reason="listing_ended_early",
            ),
            logger=integrity_logger,
        )

    @overload
    def _report_to_return(self, report: MemberListReport) -> MemberListReport: ...
    @overload
    def _report_to_return(
        self, report: MemberListReport | None
    ) -> MemberListReport | None: ...
    def _report_to_return(
        self, report: MemberListReport | None
    ) -> MemberListReport | None:
        """``report``, as a public call returns it: with a :meth:`_listing_error`
        of its own. The same report object for as long as the caller holds
        it."""
        if report is None or report.error is None:
            return report
        given = self._report_given(report)
        if given is not None:
            return given
        made = replace(report, error=self._listing_error())
        with self._given_report_lock:
            # Another call can have given one out since: both callers get that one.
            given = self._report_given(report)
            if given is None:
                given = made
                self._given_report = (report, ref(given))
        return given

    def _report_given(self, report: MemberListReport) -> MemberListReport | None:
        """The copy of ``report`` that a caller got and still holds, if there is one."""
        entry = self._given_report
        return entry[1]() if entry is not None and entry[0] is report else None

    def _listed_in_index_order(self) -> list[ArchiveMember]:
        """``_listed`` in the order the archive's index lists them, which decides which
        of two same-name members is current.

        The walk's order, unless a backend whose walk is not its index learns the
        index's order only at the end (a ZIP read from a pipe walks its local headers,
        and the central directory, read last, decides).
        """
        return self._listed

    def _drop_listed(self, dropped: list[ArchiveMember]) -> None:
        """Take members the walk has yielded out of the listing, at the end of the walk:
        the backend has learned that the archive's index does not list them.

        They keep their ids, so the ids of the listing have gaps where they were, and
        nothing changes them from here (``member_state_final``).

        Safe for the cursors that read ``_listed`` by position only when the backend
        calls it from the end of its walk under a forward pass: that pass's single
        cursor is then past every member, and ``ReaderState.acquire_pass`` refuses a
        second operation beside it, so no cursor stands behind a dropped member.
        """
        gone = {id(member) for member in dropped}
        for member in dropped:
            # Every member the walk yielded has its id (``_pull_member``).
            assert member._member_id is not None
            self._dropped_listed.add(member._member_id)
        self._listed = [member for member in self._listed if id(member) not in gone]
        # One pass per name: dropping one member at a time would rebuild a shared
        # name's entry once per member.
        for name in {member.name for member in dropped}:
            self._unindex_members(name, gone)
        # The index has spoken for them: they are not in it.
        _settle_listing(dropped)

    def _close_walk(self) -> None:
        """Close a walk that has not ended: at reader teardown, or when a pull failed."""
        close = getattr(self._walk, "close", None)
        self._walk = None
        if close is not None:
            close()

    def _abandon_walk(self, exc: BaseException) -> None:
        """A pull failed without terminal damage: discard the walk, or poison it."""
        self._close_walk()
        if isinstance(exc, CallerStop) and not isinstance(exc, ProviderStop):
            # The caller's answer to a finding the walk delivered: it holds for every
            # later pull, in random access too. A walk started over would replay the
            # logged diagnostic without delivering it, and so list past the stop.
            self._walk_stop = KeptError.of(exc)
        if self._walk_done and not self._streaming and self._walk_stop is None:
            # The policy refused the walk's end (``_end_walk``), and nothing is left to
            # walk: the listing stands, with the damage it ended on.
            return
        if self._streaming or self._walk_stop is not None:
            # The pass has already yielded the prefix, so it cannot be walked again
            # without handing the caller a second object for the same member.
            self._walk_failure = exc
            # The prefix keeps ``member_state_final`` false: the walk that would have
            # completed its listing failed, which settles nothing.
            return
        # A later call starts over, and ``_iter_members`` yields the same order;
        # ``_pull_member`` replays the positions the failed walk reached onto the same
        # objects. A random-access pass that already holds members of this walk (TAR's
        # one-pass walk) pulls up to its own position again
        # (``_ProgressivePassIterator._step_locked``), so it gets those same objects.
        self._listed = []
        self._listed_by_name = {}
        self._walk_position = 0
        self._listing_tracker.reset()

    def _drain_walk(self) -> None:
        """Pull to the end of the walk, in batches of ``_DRAIN_BATCH`` members.

        Each batch takes ``_walk_lock`` once, and the end of each is a checkpoint: a
        ``close()`` that came during the batch (from a diagnostic callback the batch
        ran, or from another thread) stops the drain with the closed error, the last
        batch included, so the call does not return a listing of a closed reader."""
        state = self._state
        while True:
            with self._walk_lock:
                done = self._pull_members_locked(_DRAIN_BATCH) is None
            state.check_open("listing")
            if done:
                return

    def _walk_ahead(self) -> None:
        """Drain a streaming walk before its pass reads data; a failure waits for it.

        Every streaming pass over a reader with an upfront list runs this at its start
        (:meth:`_begin_forward_pass`), so ``members_report_if_available()`` answers the
        same inside the pass as before it. It reads the index only, no member data:
        ZIP on a seekable source reads its directory once, then member data forward
        only. A pull that fails poisons the walk as in any streaming pass, and the pass
        then yields the members listed before it and raises it when it gets there, as
        it would with the listing and the data interleaved. Terminal damage is kept in
        ``_walk_error`` and raised at the end of the pass as usual, and the limit check
        at the end of the walk is left to the pass as well.
        """
        assert self._streaming
        if self._walk_done or not self._state.begin_materialization():
            return
        try:
            self._drain_walk()
        except (Exception, CallerStop) as exc:
            if exc is not self._walk_failure:
                raise
            self._walk_failure_unraised = True
        finally:
            self._state.fail_materialization()

    def _ensure_walked(self) -> None:
        """Drain the walk under the first-touch election, without resolving links.

        For the consumers that need the whole list but not its link targets: the peek
        and a backend's own random-access data pass. Under ``CONCURRENT`` a caller that
        overlaps another thread's walk or materialization waits for it; without it the
        overlap raises, as materialization does. The election is handed back unpublished
        afterwards, so ``members()`` can still resolve links and publish.
        """
        # A walk published while we waited on the election has ended too. One a caller's
        # stop ended is pulled again, which raises the stop again.
        if (
            not self._walk_done or self._walk_stop is not None
        ) and self._state.begin_materialization():
            try:
                self._drain_walk()
            finally:
                self._state.fail_materialization()
        self._listing_tracker.assert_within_limits()

    def _own_member(self, member: ArchiveMember) -> ArchiveMember | None:
        """The listed object ``member`` stands for: itself, or the member a
        ``replace()`` copy was made from. ``None`` for one this reader did not list.

        A late field a read fills (``size``) goes on this object, never on a copy
        (``ArchiveMember.replace``).
        """
        member_id = member._member_id
        if member_id is None or member._archive_id != self._archive_id:
            return None
        for listed in self._listed:
            if listed is member or listed._member_id == member_id:
                return listed
        return None

    def _refresh_member_levels(self) -> None:
        """Raise listed members whose data a codec's block or frame checks have
        covered since the last call (``checked_spans``). A member stream runs it
        before it syncs its member's level. Default: nothing; the compressed TAR
        reader overrides it."""

    def _level_member(self, member: ArchiveMember) -> ArchiveMember:
        """The member whose verification level a stream of ``member`` raises.

        The reader's own object (``_own_member``), so a stream opened from a
        ``replace()`` copy raises what the listing holds; ``member`` itself when this
        reader did not list it. Looks at the member's listing position first, so the
        usual case costs no scan.
        """
        idx = member._member_id
        if idx is not None and member._archive_id == self._archive_id:
            listed = self._listed
            if 0 <= idx < len(listed) and listed[idx]._member_id == idx:
                return listed[idx]
        own = self._own_member(member)
        return member if own is None else own

    def _listed_members(self) -> Iterator[ArchiveMember]:
        """The listed members for a backend's own data pass, then the walk's damage.

        Streaming pulls through the shared forward pass, so the pass registers,
        finalizes and publishes like every other backend's. Random access drains the
        walk first; a pass that reaches the end then finalizes its links and publishes
        the listing as the streaming pass does, so a 7z or RAR4 symlink whose target is
        its data has that target after the pass in both modes. A pass abandoned early
        never gets here and resolves nothing. No ``members()`` call runs beside the
        pass in either mode, so the pass is the one that publishes;
        ``_finalize_pass_links`` still goes through the election, as a defence.
        """
        if self._streaming:
            yield from self._begin_forward_pass()
            return
        self._ensure_walked()
        yield from list(self._listed)
        self._finalize_pass_links(error=self._walk_error)
        self._raise_listing_error()

    def _materialize_members(self) -> _Materialized:
        """Materialize members into one report plus name index.

        ``CorruptionError`` / ``TruncatedError`` during listing publish an incomplete
        report. Resource limits, interrupts, and all other failures leave the reader
        unmaterialized and propagate unchanged. A failure in link resolution keeps the
        walk: the members may already have been handed out by a peek, and a retry
        resolves the links that were not finished.
        """
        published = self._published_within_limits()
        if published is not None:
            return published

        if not self._state.begin_materialization():
            # Another thread published while we waited (or cache was already ready).
            published = self._published_within_limits()
            assert published is not None
            return published

        try:
            self._drain_walk()
            # Prefer the original listing error on the report; leave unresolved links
            # as-is when a secondary link-target fault is swallowed.
            holder = self._finalize_and_publish(self._walk_error, child_scope=True)
            # Link resolution runs diagnostic callbacks too: a checkpoint after them.
            self._state.check_open("listing")
            self._state.complete_materialization()
            return holder
        except BaseException:
            # MUST be BaseException, not Exception: a KeyboardInterrupt/MemoryError/
            # SystemExit raised mid-scan (7z folder decode, TAR header walk, a bomb) would
            # otherwise leave cache_state stuck at MATERIALIZING forever — a non-concurrent
            # reader then raises a misleading "materialization already in progress", and a
            # CONCURRENT waiter blocks on the CV with no owner left to notify it. We reset
            # the election state and re-raise so the interrupt still propagates unchanged.
            # The walk has already discarded itself, if it was the walk that failed.
            self._materialized = None
            self._state.fail_materialization()
            raise

    def _published_within_limits(self) -> _Materialized | None:
        """The published listing, or ``None``; a published one is re-checked first.

        A link target read on request after publication (``_read_link_target_on_request``)
        is weighed without enforcing, so the totals can cross a limit after the report
        was published; the listing methods then refuse it on the way out.
        """
        materialized = self._materialized
        if materialized is not None:
            self._listing_tracker.assert_within_limits()
        return materialized

    def _list_before_extraction(self) -> None:
        """List the archive before an extraction, if this reader lists first.

        Called by the extraction coordinator before its pass. On a random-access reader
        the default lists every member first, with the limits enforced, so nothing is
        written from an archive over them. A backend whose listing is itself a scan of
        the data may instead list as members arrive during the pass (TAR, a sequential
        format: :meth:`_pass_reads_through_walk`), and not decode the archive twice. A
        streaming reader always does that: its one pass is the listing. Every pass
        enforces the limits as it registers members.

        A listing that ends in damage does not raise here: the pass writes the
        members listed before it and then raises the damage, as a TAR pass does.

        A random-access pass that reads through the walk
        (:meth:`_pass_reads_through_walk`) lists as members arrive too, until the walk
        has ended: it registers each member with the limits enforced, so
        ``ResourceLimitError`` is raised at the member that crosses a cap, before it is
        written, as ``members()`` raises it. The members before it are written, as a
        streaming pass writes them (DR-5).
        """
        if not self._streaming and (
            self._walk_done or not self._pass_reads_through_walk()
        ):
            self._materialize_members()

    def _pass_reads_through_walk(self) -> bool:
        """Whether a random-access pass reads member data through the walk.

        A backend whose listing is a scan of the data (TAR, a sequential format) says
        yes: until the walk has ended, ``stream_members()`` and extraction then share
        one forward pass with it, through :meth:`_open_member_in_walk`, and a solid
        archive is decoded once instead of once for the headers and again for the
        data. False by default. A backend with file copies (``FileCopyPass``) must not
        say yes: this pass does not take them."""
        return False

    def _open_member_in_walk(self, member: ArchiveMember) -> MemberStreamParts:
        """``member``'s data for a pass that reads through the walk
        (:meth:`_pass_reads_through_walk`): through the walk's own stream when the walk
        is at the start of the member's data, else through a view of its own (a pass
        started after an earlier one was left part-way finds the walk past the members
        the list holds). The pass has the reader to itself and closes the stream before
        anything else reads the walk, so nothing moves the walk under a stream still
        read."""
        raise NotImplementedError

    # --- Registering each member the walk yields, and its presentation checks ---------

    def _account_archive_comment(self) -> None:
        self._listing_tracker.account_archive_comment(self._archive_comment())

    def _archive_comment(self) -> str | None:
        """The archive comment, weighed before the member walk starts.

        ``ArchiveInfo``'s by default. A backend whose ``ArchiveInfo`` can cost a pass
        over its index (ZIP's ``member_count``) answers directly, so starting the walk
        does not walk the index first.
        """
        return self._get_archive_info().comment

    def _register_member(
        self,
        idx: int,
        member: ArchiveMember,
    ) -> None:
        """Assign identity, run backend-independent presentation checks, and account.

        Runs when the walk pulls the member at ``idx``. A walk started over after a
        discarded failure (``_abandon_walk``) pulls the same positions onto the same
        objects (``_pull_member``); their presentation checks, counted by position in
        ``_walk_presented``, are not repeated, so a deceptive name is reported once
        whichever backend built it. A check whose emit raised is not counted as run, so
        a strict policy refuses again on the retry; the emits before it are replayed
        from ``_presenting`` rather than counted twice (``_present_member``). The
        listing tracker was reset with the discarded walk, so the member is counted
        again.
        """
        member._member_id = idx
        member._archive_id = self._archive_id
        if member.type is MemberType.HARDLINK and member.link_target:
            # A hard link names another member, so its target lists in that member's
            # name form, whichever reader built it (``normalize_hardlink_target``).
            # Done before the presentation checks below, which look the target up.
            member.link_target = normalize_hardlink_target(member.link_target)
        # A nested reader's members are checked again, by name, as the outer
        # listing lists them (``ReaderContext.open_nested``): only once, there.
        if idx >= self._walk_presented and not self._nested_depth:
            # Both lookups read only the members before this one: it is indexed after
            # registration. A hard link is looked up only when it is one, so the
            # common member pays two dict lookups.
            names_final = self._NAMES_FINAL_AT_REGISTRATION
            earlier = self._earlier_same_name(member) if names_final else None
            nul_in_name = names_final and "\x00" in member.name
            to_symlink = (
                member.type is MemberType.HARDLINK
                and bool(member.link_target)
                and self._hardlink_names_symlink(member)
            )
            if (
                name_controls_possible(member)
                or earlier is not None
                or to_symlink
                or nul_in_name
            ):
                self._present_member(idx, member, earlier, to_symlink, nul_in_name)
            self._walk_presented = idx + 1
        is_symlink = member.type is MemberType.SYMLINK
        if member.link_target == "" and (
            is_symlink or member.type is MemberType.HARDLINK
        ):
            # A target the header carries (TAR, RAR5, ISO Rock Ridge) is set while the
            # member is typed, so this is the first place every backend's passes share.
            # Emit first and clear after: a strict policy that raises here leaves the
            # member as it was, so a walk started over reports it again.
            self._emit_empty_link_target(member)
            member.link_target = None
            member._link_target_resolved = True
        # Settled when its listing resolves links.
        member._listing_pending = True
        if (
            is_symlink
            and member.link_target is None
            and not member._link_target_resolved
            and self._LINK_TARGETS_IN_DATA
        ):
            member._link_target_unread = True
        self._listing_tracker.account_member(member)

    def _register_run(self, position: int, run: Sequence[ArchiveMember]) -> bool:
        """:meth:`_register_member` for the plain members of ``run``
        (:meth:`_iter_members`), and their place in the listing and its index, at once.

        ``False``, with nothing listed, when a member may need more than its identity:
        a name listed already, one to report, a limit in reach, a nested listing, or
        one started over. The caller then registers them one by one, so every report
        and refusal comes from there, at the member it is about."""
        if self._nested_depth or position < self._walk_presented:
            return False
        names = {member.name: member for member in run}
        index = self._listed_by_name
        text = "".join(names)
        if (
            len(names) != len(run)
            or not text.isascii()
            or "\0" in text
            or not index.keys().isdisjoint(names)
        ):
            return False
        # A file and a directory of one name (``_earlier_same_name``).
        for name in names:
            other = name[:-1] if name[-1:] == "/" else name + "/"
            if other in index or other in names:
                return False
        if not self._listing_tracker.account_run(run):
            return False
        archive_id = self._archive_id
        for member_id, member in enumerate(run, position):
            member._member_id = member_id
            member._archive_id = archive_id
            member._listing_pending = True
        index.update(names)
        self._listed.extend(run)
        self._walk_position = self._walk_presented = position + len(run)
        return True

    def _earlier_same_name(self, member: ArchiveMember) -> ArchiveMember | None:
        """The latest member listed before ``member`` under its name, or under its
        name with or without a final ``/``, when the two are not both directories and
        each is current or superseded by a later same-name member
        (``_superseded_by_name``) (``MEMBER_NAME_DUPLICATE``). ``None`` otherwise,
        the common case.

        A backend's superseded versions (a RAR file version, an older ISO 9660
        version) are not current and take no part, as in
        :func:`_apply_last_entry_wins_is_current`. A nested reader's copy superseded
        by a later same-name member does (``_superseded_by_name``): the inner reader
        leaves its names to this listing, and that copy is a duplicate, not a
        version.

        "Earlier" is the listing's order, whatever order the archive's own index
        keeps (a ZIP's central directory): that index decides only which copy is
        current.
        """
        if not (member.is_current or member._superseded_by_name):
            return None
        index = self._listed_by_name
        name = member.name
        held = index.get(name)
        other = index.get(name[:-1] if name.endswith("/") else name + "/")
        if held is None and other is None:
            return None
        found: ArchiveMember | None = None
        for entry in (held, other):
            if entry is None:
                continue
            for candidate in reversed(entry if isinstance(entry, list) else (entry,)):
                if candidate.is_current or candidate._superseded_by_name:
                    if found is None or (candidate._member_id or 0) > (
                        found._member_id or 0
                    ):
                        found = candidate
                    break
        if found is None or (
            found.type is MemberType.DIRECTORY and member.type is MemberType.DIRECTORY
        ):
            return None
        return found

    def _emit_name_duplicates(self, members: Sequence[ArchiveMember]) -> None:
        """Report ``MEMBER_NAME_DUPLICATE`` over ``members``, in listing order, for
        a backend whose names are not final when the walk registers them
        (``_NAMES_FINAL_AT_REGISTRATION``): the same rule as
        :meth:`_earlier_same_name`, decided once the names are.

        The backend calls it once, after the last rename. Every member here is
        compared: such a backend lists no superseded versions of its own.

        A nested reader reports nothing here: the outer listing checks the names,
        once, as it lists them (``_register_member``, ``_superseded_by_name``).
        """
        if self._nested_depth:
            return
        # By name: the position in ``members`` of the latest member so far, and it.
        latest: dict[str, tuple[int, ArchiveMember]] = {}
        for position, member in enumerate(members):
            name = member.name
            found = max(
                (
                    latest[key]
                    for key in (name, name[:-1] if name.endswith("/") else name + "/")
                    if key in latest
                ),
                default=None,
                key=lambda entry: entry[0],
            )
            latest[name] = (position, member)
            earlier = (
                None
                if found is None
                or (
                    found[1].type is MemberType.DIRECTORY
                    and member.type is MemberType.DIRECTORY
                )
                else found[1]
            )
            nul_in_name = "\x00" in name
            if earlier is not None or nul_in_name:
                self._emit_presentation_shapes(
                    member, earlier, to_symlink=False, nul_in_name=nul_in_name
                )

    def _hardlink_names_symlink(self, member: ArchiveMember) -> bool:
        """Whether the hard link ``member`` names a symlink listed before it
        (``MEMBER_READERS_DISAGREE``, ``hardlink_to_symlink``)."""
        target = self._find_link_target(member)
        return target is not None and target.type is MemberType.SYMLINK

    def _emit_presentation_shapes(
        self,
        member: ArchiveMember,
        earlier: ArchiveMember | None,
        to_symlink: bool,
        nul_in_name: bool = False,
    ) -> None:
        """Report a name an earlier member has, a hard link to a symlink and a NUL in
        a name: shapes every format can hold, which readers make different trees of."""
        collector = self._diagnostics_collector
        if nul_in_name:
            collector.emit(
                code=DiagnosticCode.MEMBER_READERS_DISAGREE,
                message=(
                    f"{member.type.value.capitalize()} {quoted(member.name)} has a NUL "
                    "in its name: it is listed with the whole stored name, and "
                    "extraction skips it under every policy, since no filesystem takes "
                    "one (a filter that rewrites the name, such as sanitize_names, "
                    "writes it); unzip writes the name up to the NUL and 7-Zip refuses "
                    "the archive."
                ),
                context=ReaderDisagreementContext(
                    archive_name=self._archive_name,
                    member_name=member.name,
                    member_id=member._member_id,
                    shape="nul_in_name",
                ),
                member=member,
                attach_to_member=True,
                logger=integrity_logger,
            )
        if earlier is not None:
            collector.emit(
                code=DiagnosticCode.MEMBER_NAME_DUPLICATE,
                message=(
                    f"{member.type.value.capitalize()} {quoted(member.name)} has the "
                    f"name of an earlier {earlier.type.value} "
                    f"(member {earlier._member_id}): the later member supersedes it, "
                    "as tar -x and unzip write them, but another reader may keep the "
                    "first or refuse the archive."
                ),
                context=NameDuplicateContext(
                    archive_name=self._archive_name,
                    member_name=member.name,
                    member_id=member._member_id,
                    earlier_member_id=earlier._member_id,
                    earlier_type=earlier.type.value,
                    member_type=member.type.value,
                ),
                member=member,
                attach_to_member=True,
                logger=integrity_logger,
            )
        if to_symlink:
            collector.emit(
                code=DiagnosticCode.MEMBER_READERS_DISAGREE,
                message=(
                    f"Hard link {quoted(member.name)} names the symlink "
                    f"{quoted(member.link_target or '')}: it links to the symlink, as "
                    "link() does on Linux, but another reader may link to the "
                    "symlink's target instead."
                ),
                context=ReaderDisagreementContext(
                    archive_name=self._archive_name,
                    member_name=member.name,
                    member_id=member._member_id,
                    shape="hardlink_to_symlink",
                ),
                member=member,
                attach_to_member=True,
                logger=integrity_logger,
            )

    def _present_member(
        self,
        idx: int,
        member: ArchiveMember,
        earlier: ArchiveMember | None = None,
        to_symlink: bool = False,
        nul_in_name: bool = False,
    ) -> None:
        """Run the name and link-target checks for the member at ``idx``, and report
        the shapes :meth:`_emit_presentation_shapes` names.

        One member can make several of these emits (a name and a target, up to three
        codes each). If a later one raises, the earlier ones already count, so a walk
        started over replays this position's log rather than emitting them again, and
        the emit that raised raises again from the log. A streaming walk is never
        started over, so it keeps no log.
        """
        collector = self._diagnostics_collector
        if self._streaming:
            emit_member_name_controls(
                collector, member=member, archive_name=self._archive_name
            )
            emit_link_target_controls(
                collector, member=member, archive_name=self._archive_name
            )
            self._emit_presentation_shapes(member, earlier, to_symlink, nul_in_name)
            return
        if self._presenting is None or self._presenting[0] != idx:
            self._presenting = (idx, EmitLog())
        with collector.replaying(self._presenting[1]):
            emit_member_name_controls(
                collector, member=member, archive_name=self._archive_name
            )
            # A target the header carries is known now. A target stored as member
            # data is checked when it is read (`_resolve_link_target`), so each
            # member is checked once either way.
            emit_link_target_controls(
                collector, member=member, archive_name=self._archive_name
            )
            self._emit_presentation_shapes(member, earlier, to_symlink, nul_in_name)
        self._presenting = None

    def _emit_empty_link_target(self, member: ArchiveMember) -> None:
        """Report a symlink or hard link whose stored target is the empty string.

        No filesystem takes an empty path as a link target, and an empty name matches
        no member, so the archive records no target for this link, the same as a
        writer that stored none. It is presented
        the same way: ``link_target`` unset, and extraction records
        ``LINK_TARGET_UNAVAILABLE`` for it instead of passing ``""`` to ``os.symlink``.
        """
        self._emit_link_target_unavailable(
            member,
            reason="target_empty",
            message=(
                f"The {'symlink' if member.type is MemberType.SYMLINK else 'hard link'} "
                f"target of {quoted(member.name)} is stored as an empty "
                f"string; leaving link_target unset."
            ),
            target_in_archive=False,
        )

    # --- Member diagnostics that backends emit ----------------------------------------

    def _emit_timestamp_invalid(
        self,
        member: ArchiveMember,
        member_id: int,
        issue: TimestampIssue,
        *,
        log: logging.Logger | None = logger,
    ) -> None:
        """Report one ``MEMBER_TIMESTAMP_INVALID`` finding, attached to ``member``.

        ``member_id`` is the walk position, as for :meth:`_emit_link_target_unavailable`:
        backends call this while typing the member. ``log=None`` uses the collector's
        own logger.
        """
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
            message=issue.message,
            context=MemberTimestampContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                field=issue.field,
                source=issue.source,
                value_repr=issue.value_repr,
            ),
            member=member,
            attach_to_member=True,
            logger=log,
        )

    def _emit_directory_data_ignored(
        self, member: ArchiveMember, member_id: int, *, reach: str | None = None
    ) -> None:
        """Report one ``MEMBER_DATA_IGNORED`` finding, attached to ``member``.

        ``member`` is a ``DIRECTORY`` whose header declares a non-zero size, or whose
        body is larger than an empty one (a declared size of 0 over real bytes; the
        backend decides what an empty body takes, since the Java ``jar`` tool deflates
        one for every directory it writes). No format gives a directory entry content,
        and every official tool creates the directory and drops the bytes silently;
        archivey does the same on extraction but says so (DR-3). A declared size opens
        through ``open()``, and gets a stream from ``stream_members()``, where the
        backend can decode the body (RAR delivers stored data only); a declared size
        of 0 has nothing to read in either. ``reach`` replaces the clause on where a
        declared size can be read, for a backend whose pass could not offer the bytes.
        """
        assert member.size or member.compressed_size, (
            "only a directory with a body is reported"
        )
        if member.size:
            what = f"declares {member.size} bytes of data"
            if reach is None:
                reach = (
                    "open() and stream_members() deliver them where they can be decoded"
                )
        else:
            what = f"declares no data but stores a {member.compressed_size}-byte body"
            reach = "a declared size of 0 leaves nothing to read"
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_DATA_IGNORED,
            message=(
                f"Directory {quoted(member.name)} {what}; extraction creates the "
                f"directory and does not write them ({reach})."
            ),
            context=DirectoryDataContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                size=member.size or 0,
                compressed_size=member.compressed_size,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _emit_special_file_has_data(
        self, member: ArchiveMember, member_id: int | None
    ) -> None:
        """Report ``MEMBER_SPECIAL_FILE_HAS_DATA`` for a ``FILE`` whose stored type is a
        device, FIFO or socket (``extra["special_file_type"]`` is set), attached to
        ``member``. ``member_id`` is the walk position, as for
        :meth:`_emit_timestamp_invalid`, or ``None`` when neither the caller nor the
        member has one (a re-type in :meth:`_apply_reparse_data`)."""
        code, message, context = special_file_has_data_report(member)
        self._diagnostics_collector.emit(
            code=code,
            message=message,
            context=replace(
                context, archive_name=self._archive_name, member_id=member_id
            ),
            member=member,
            attach_to_member=True,
        )

    def _emit_name_fallback_encoding(
        self,
        member: ArchiveMember,
        member_id: int,
        *,
        codec: str,
        format_label: str,
        why: str = "is not valid UTF-8 and declares no encoding its bytes fit",
    ) -> None:
        """Report one ``MEMBER_NAME_FALLBACK_ENCODING`` finding, attached to ``member``:
        its name declares no encoding usable for its bytes and is not valid UTF-8, so
        ``codec`` (the caller's ``fallback_encoding``, a guess, the format's own
        fallback, or ``"surrogateescape"``) decoded it, and a different fallback could
        change it. ``why`` says why the name reached the fallback, for the message.
        ``member_id`` is the walk position, as for :meth:`_emit_timestamp_invalid`.
        """
        how = (
            "with surrogate escapes"
            if codec == "surrogateescape"
            else f"with the fallback encoding {codec!r}"
        )
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING,
            message=(
                f"{format_label} member name {why}; decoded {how}, so a different "
                f"fallback_encoding could change it: {quoted(member.name)}"
            ),
            context=NameEncodingContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                raw_name_base64=raw_name_to_base64(member.raw_name),
                fallback_encoding=codec,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )
        member.name_encoding = codec
        member._name_fallback_reported = True

    def _emit_name_encoding_mismatch(
        self,
        member: ArchiveMember,
        member_id: int,
        *,
        codec: str,
        declared: str = "ZIP member name has its UTF-8 flag set",
        how: str | None = None,
    ) -> None:
        """Report ``MEMBER_NAME_ENCODING_MISMATCH`` on ``member``: the archive declares
        its name UTF-8 (by default, a set ZIP UTF-8 flag), its bytes are not valid
        UTF-8, and ``codec`` decoded it. ``declared`` and ``how`` word the message;
        ``how`` defaults to ZIP's decode as an unflagged name. ``member_id`` is the walk
        position."""
        if how is None:
            how = f"decoded as an unflagged name with {codec!r}"
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_NAME_ENCODING_MISMATCH,
            message=(
                f"{declared}, but its bytes are not UTF-8; {how}: {quoted(member.name)}"
            ),
            context=NameEncodingContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                raw_name_base64=raw_name_to_base64(member.raw_name),
                fallback_encoding=codec,
                declared_encoding="utf-8",
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _watch_unverified_read(
        self,
        stream: BinaryIO,
        member: ArchiveMember,
        *,
        size: int | None,
        check: Literal[
            "weak_open_check", "confirm_budget_exhausted", "no_password_check"
        ]
        | Callable[[], Literal["weak_open_check", "confirm_budget_exhausted"] | None],
        format_label: str,
        digest: str,
        why: str,
        seek_forfeits: bool = True,
    ) -> BinaryIO:
        """Wrap ``stream`` to report ``ENCRYPTED_MEMBER_UNVERIFIED`` if it is abandoned
        before its ``digest`` (``"checksum"``, ``"integrity check"``) is reached.

        ``why`` says why the password is in doubt. The report runs at close, not
        open: a member's name and id are fixed at listing, so reading them then gives
        the open-time values. ``check`` may be a callable, for a password picked at
        the first read: it says at close which check took it, ``None`` for one
        confirmed (no report).
        """

        def report(reason: str) -> None:
            decided = check() if callable(check) else check
            if decided is None:
                return
            missed = (
                f"gave up its {digest} by seeking"
                if reason == "seek"
                else f"was closed before its {digest} was reached"
            )
            self._diagnostics_collector.emit(
                code=DiagnosticCode.ENCRYPTED_MEMBER_UNVERIFIED,
                message=(
                    f"Encrypted {format_label} member {quoted(member.name)} {missed}, "
                    f"and {why}: the bytes read may have been decrypted with a wrong "
                    f"password."
                ),
                context=EncryptedVerificationContext(
                    archive_name=self._archive_name,
                    member_name=member.name,
                    member_id=member._member_id,
                    check=decided,
                    reason=reason,
                ),
                member=member,
                logger=integrity_logger,
            )

        def key_in_doubt() -> bool:
            return (check() if callable(check) else check) is not None

        return UnverifiedPasswordReadWatch(
            stream,
            size=size,
            on_unverified=report,
            seek_forfeits=seek_forfeits,
            key_in_doubt=key_in_doubt,
        )

    # --- Link targets stored as member data, and Windows reparse buffers --------------

    def _ensure_link_target(self, member: ArchiveMember) -> None:
        """Populate ``link_target`` from member data when needed. Base is a no-op."""
        return

    def _resolve_link_target(self, member: ArchiveMember) -> None:
        """Run the backend's link-target hook at most once per member.

        Nothing the hook can learn changes between two calls on the same member: the
        archive's bytes are fixed and a password is reader-level, never per-open. So a
        second call only re-opens and re-decompresses the member and emits the same
        diagnostic again — which would count one targetless link twice in
        ``DiagnosticSummary.counts``, and under a ``RAISE`` disposition would raise at
        whatever later access happened to touch the member rather than during listing.

        Under the walk lock, so two threads following the same link on a
        ``CONCURRENT`` reader read and report it once: the second finds the memo. The
        walk lock and not a lock of its own: link finalization already holds it while
        it calls this, so a second lock would have to be taken in that same order
        everywhere.
        """
        with self._walk_lock:
            self._resolve_link_target_locked(member)

    def _resolve_link_target_locked(self, member: ArchiveMember) -> None:
        """:meth:`_resolve_link_target` under its lock: read the target, report what it
        found, and memo that the member is done."""
        if member.link_target is not None or member._link_target_resolved:
            return
        # A read that raises (damaged data, a method this install cannot decode)
        # established neither a target nor that there is none, so
        # ``_link_target_unread`` stays set and the member provisional.
        self._ensure_link_target(member)
        if member.type is MemberType.SYMLINK and member.link_target == "":
            # A target stored as member data (ZIP, 7z) of zero bytes. Cleared
            # before the emit, the reverse of `_register_member`: if a strict policy
            # raises here, the memo below stays unset and a later lookup reads the
            # member again and raises again (`_record_once`).
            member.link_target = None
            self._emit_empty_link_target(member)
        try:
            emit_link_target_controls(
                self._diagnostics_collector,
                member=member,
                archive_name=self._archive_name,
            )
        except BaseException:
            # A strict policy raised on a control character. Neither caller has
            # weighed the target yet, so it is not kept: a member left holding it
            # would be published uncounted. A later lookup reads it and raises
            # again, as for the empty target above. The memo goes too: a reparse
            # buffer sets it with the target.
            member.link_target = None
            member._link_target_resolved = False
            raise
        # After, not before: a hook that raised did not look and come back empty, it
        # never finished. `_finalize_links` reports an unreadable target (damage, an
        # unsupported method, a missing codec) here and lists the link without a
        # target, so marking it resolved on the way out would trade the real error for
        # a generic "Link target is unknown" when the caller opens or extracts the link.
        # A backend that catches EncryptionError returns normally, so the repeated-read
        # case this memo exists for is still covered.
        member._link_target_resolved = True
        # Final only when the read found a target or learned the archive records none.
        # A backend that reports a target it cannot reach (encrypted with no usable
        # password, PKWARE strong encryption, too long) returns normally, through
        # `_emit_link_target_unavailable` with ``target_in_archive`` true: like a
        # read that raises, that established nothing, so the member stays provisional.
        # The memo above still keeps the read from running twice.
        if (
            member.link_target is not None
            or not member.is_link
            or member._link_target_absent
        ):
            member._link_target_unread = False

    def _read_link_target_on_request(self, member: ArchiveMember) -> None:
        """Read ``member``'s target because the caller asked for this link.

        The read ``ArchiveyConfig.read_link_targets=False`` leaves to the caller:
        ``extract_all`` on a link its selector and filter accepted, and ``open()``
        following one. It fills ``link_target`` in place, and under either setting it
        is the same read link finalization would make, so a filled target is never
        read twice. The target is weighed by the listing tracker like one finalization
        reads, without enforcing: this is not a listing call, and the published report
        will carry it.
        """
        # Under the walk lock, as _resolve_link_target is: the check, the read and the
        # weighing happen once for two threads following the same link.
        with self._walk_lock:
            if member.link_target is None and not member._link_target_resolved:
                self._record_once(
                    member._member_id, partial(self._fill_link_target_locked, member)
                )

    def _fill_link_target_locked(self, member: ArchiveMember) -> None:
        """:meth:`_read_link_target_on_request` under its lock, for a caller that runs
        it in its own :meth:`_record_once`."""
        if member.link_target is not None or member._link_target_resolved:
            return
        self._resolve_link_target_locked(member)
        if member.link_target is not None:
            self._listing_tracker.account_link_target(member.link_target, enforce=False)

    def _emit_link_target_unavailable(
        self,
        member: ArchiveMember,
        *,
        reason: str,
        message: str,
        target_in_archive: bool,
        member_id: int | None = None,
    ) -> None:
        """Report that a link's target could not be read, and why.

        Every path that *looks* for a link's target and leaves ``link_target`` unset
        goes through here. That is the whole guarantee ``dev-docs/topics/extraction.md``
        and ``docs/extracting.md`` make about the ``LINK_TARGET_UNAVAILABLE`` outcome:
        it says only that extraction wrote nothing, so the *reason* has to reach the
        caller on the diagnostics channel, and ``SYMLINK_TARGET_UNAVAILABLE`` is in
        ``ARCHIVE_INTEGRITY_CODES`` so a strict policy refuses the archive outright.
        A backend that returns quietly instead makes that guarantee false.

        One path leaves the target unset without looking and does not come here:
        ``ArchiveyConfig.read_link_targets=False``, under which listing and a pass
        skip data-stored targets (``_finalize_links``). Nothing was read and nothing
        failed, and an integrity code there would have a strict policy refuse an
        archive over a setting the caller chose. A read the caller then asks for
        (``extract_all`` on an accepted link, ``open()`` following one) does look, and
        reports here like any other.

        ``target_in_archive`` says whether the archive carries a target this reader
        could not reach — compressed, split across volumes, encrypted — as against
        recording none at all. Extraction turns the first into a per-member failure and
        only the second into ``LINK_TARGET_UNAVAILABLE``, because a member the archive
        describes in full must not go missing from the output under a status that reads
        as success. The caller decides it because the caller is the only place that
        knows; inferring it downstream from "the lookup finished" is what this
        parameter replaced.

        ``member_id`` is for a backend calling this while the member is still being
        *typed*, before :meth:`_register_member` has stamped it: the member's position
        in the walk, which is the id registration will stamp, so the report names the
        member the caller will see.
        """
        member._link_target_absent = not target_in_archive
        self._diagnostics_collector.emit(
            code=DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE,
            message=message,
            context=SymlinkTargetContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member._member_id
                if member._member_id is not None
                else member_id,
                reason=reason,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _emit_link_target_too_long(
        self, member: ArchiveMember, *, member_id: int | None = None
    ) -> None:
        """Report a data-stored link target over :data:`MAX_LINK_TARGET_BYTES`.

        The archive does carry a target, so ``target_in_archive`` is true: extraction
        fails the member rather than reporting it as a link the archive left empty, and
        ``SYMLINK_TARGET_UNAVAILABLE`` being an integrity code makes a strict policy
        refuse the whole archive.
        """
        self._emit_link_target_unavailable(
            member,
            reason="target_too_long",
            message=(
                f"The symlink target of {quoted(member.name)} is longer than "
                f"{MAX_LINK_TARGET_BYTES} bytes; treating it as corrupt and leaving "
                f"link_target unset."
            ),
            target_in_archive=True,
            member_id=member_id,
        )

    def _read_link_target_data(
        self,
        member: ArchiveMember,
        open_data: Callable[[], AbstractContextManager[ReadableStream]],
        *,
        is_reparse_point: bool,
    ) -> bytes | None:
        """Read a symlink member's data for its target, never past the cap.

        A member whose declared size is over :data:`MAX_LINK_TARGET_BYTES` is refused
        without opening it: this reports the member and returns ``None``. That is the
        path every over-long ZIP or 7z target takes, because both always declare a size.

        Otherwise the read asks for at most the cap + 1 bytes, and an answer over the
        cap is refused the same way. Where the backend's stream verifies the declared
        size — ZIP always, 7z whenever checksums are verified, the default — a member
        whose data runs past a size under the cap never gets that far: reaching its
        declared size with data left over raises ``CorruptionError`` there, as for any
        other member whose data disagrees with its header. The byte bound is what holds
        where the size is unknown or not verified.

        A Windows reparse buffer is never refused here, because its data may turn out to
        be ordinary file content (see :meth:`_apply_reparse_data`) that stays readable at
        any length. It is read as far as the buffer's own header says it runs — the
        8-byte header, then the payload length it declares, at most 0xFFFF — which is
        everything :func:`parse_reparse_data` looks at. The target it yields is held to
        the cap there.

        Both reads ask for one byte past what they need. On a member that is exactly
        that long, the extra byte reaches end of stream, so its checksum is verified as
        a whole read would. On a reparse buffer, a byte there means the data runs on
        past the buffer, which then does not parse as one.
        """
        if not self._link_data_refused_by_size(
            member, is_reparse_point=is_reparse_point
        ):
            self._check_member_method(member)
            with open_data() as stream:
                data = self._read_bounded_link_data(
                    stream, is_reparse_point=is_reparse_point
                )
            if is_reparse_point or len(data) <= MAX_LINK_TARGET_BYTES:
                return data
        self._emit_link_target_too_long(member)
        return None

    @staticmethod
    def _link_data_refused_by_size(
        member: ArchiveMember, *, is_reparse_point: bool
    ) -> bool:
        """Whether ``_read_link_target_data`` refuses ``member`` without opening it."""
        declared = member.size
        return (
            not is_reparse_point
            and declared is not None
            and declared > MAX_LINK_TARGET_BYTES
        )

    @staticmethod
    def _read_bounded_link_data(
        stream: ReadableStream, *, is_reparse_point: bool
    ) -> bytes:
        """The bytes ``_read_link_target_data`` reads from an opened link member.

        Split out so a backend that reads a link's bytes ahead of its resolution (7z,
        from a shared folder decode) reads exactly what a direct read would, and the
        later resolution over those bytes answers the same.
        """
        if is_reparse_point:
            header = read_exact(stream, REPARSE_HEADER_BYTES)
            return header + read_exact(stream, reparse_payload_length(header) + 1)
        return read_exact(stream, MAX_LINK_TARGET_BYTES + 1)

    def _link_target_from_data(
        self,
        member: ArchiveMember,
        open_data: Callable[[], AbstractContextManager[ReadableStream]],
        *,
        reparse_fallback: MemberType | None,
    ) -> None:
        """Fill ``link_target`` from the member's data (ZIP, 7z).

        ``reparse_fallback`` is ``None`` for a plain symlink. For a Windows reparse
        point it is the ``fallback_type`` of :meth:`_apply_reparse_data`: the data is
        a REPARSE_DATA_BUFFER, which decoded as UTF-8 would be reported as the target.
        """
        # The zero-data reparse point does not appear here:
        # `_settle_empty_reparse_point` settles it while the member is being typed.
        # The read is capped (`_read_link_target_data`): the data is compressed, so an
        # uncapped read let a small archive decode to gigabytes here.
        try:
            data = self._read_link_target_data(
                member, open_data, is_reparse_point=reparse_fallback is not None
            )
        except EncryptionError as exc:
            # A symlink's target is its file data, so without the password there is
            # nothing to decode. Listing has to stay usable without one, so the member
            # keeps its type and the reason travels on the diagnostics channel instead
            # — silence here would make extraction skip the link with no explanation.
            reason, message = self._locked_link_target_report(member, exc)
            self._emit_link_target_unavailable(
                member,
                reason=reason,
                message=message,
                # The archive does carry the target; it is locked, not missing. So this
                # member fails the way the encrypted file next to it does, rather than
                # disappearing from the output under a status that reads as success.
                target_in_archive=True,
            )
            return
        if data is None:
            return
        if reparse_fallback is not None:
            self._apply_reparse_data(member, data, fallback_type=reparse_fallback)
        else:
            member.link_target = data.decode("utf-8", errors="surrogateescape")

    def _locked_link_target_report(
        self, member: ArchiveMember, exc: EncryptionError
    ) -> tuple[str, str]:
        """The ``(reason, message)`` for a link target its encryption kept unread."""
        if is_unverified_data_error(exc):
            # Nothing confirmed the password before the data failed its check: a wrong
            # password or a damaged member, and nothing here can say which.
            return "password_or_damage", (
                f"The symlink target of {quoted(member.name)} failed its integrity "
                f"check; the password may be wrong or the member may be corrupt. "
                f"Leaving link_target unset."
            )
        return "password_required", (
            f"Cannot read the symlink target of {quoted(member.name)} without the "
            f"correct password; leaving link_target unset."
        )

    def _settle_empty_reparse_point(
        self,
        member: ArchiveMember,
        *,
        reparse_fallback: MemberType | None,
        member_id: int,
    ) -> None:
        """Settle, while it is typed, a reparse point the writer stored no data for."""
        if reparse_fallback is not None and member.size == 0:
            # A writer that stores no data for a reparse point has recorded no target
            # for it, and that is knowable from the header alone — no read, and so no
            # dependence on this being a seekable pass. Deciding it here rather than in
            # the link-target hook is what makes streaming agree: under
            # `read_link_targets=False` that hook runs only when extraction reads the
            # link, and a RAR pass runs it at EOF, after extraction has already decided
            # what to do with the member, which left a 7-Zip junction raising instead
            # of taking the recorded outcome. Here it needs no read at all.
            self._apply_reparse_data(
                member, b"", fallback_type=reparse_fallback, member_id=member_id
            )

    def _apply_reparse_data(
        self,
        member: ArchiveMember,
        data: bytes,
        *,
        fallback_type: MemberType,
        member_id: int | None = None,
    ) -> None:
        """Set ``link_target`` (and ``is_junction``) from a Windows reparse buffer.

        This answers the target question outright — it either produces a target or
        records that the archive holds none — so it marks the lookup done. A backend
        that already has the buffer, or already knows there is none, can therefore call
        it while the member is being typed, and ``_resolve_link_target`` will not run
        the hook again later. That matters wherever the hook runs late: at EOF in a
        RAR pass, or under ``read_link_targets=False`` only when the link is read, after
        extraction has decided what to do with the member. A ZIP or 7z pass under the
        default runs it when it reaches the member. When a report raises, the lookup is
        not done and the member keeps the type it was listed with, so a later lookup
        answers the same and raises again.

        The reparse tag that separates a junction from a symlink is the first field of
        that buffer, and the buffer is the member's *data*, so this is the same
        listing-from-data path a symlink target already takes — see
        :mod:`archivey.internal.windows_reparse`.

        The attribute bit that gets a member here says it *was* a reparse point on the
        source filesystem. It does not promise the archive carries the buffer, and it
        does not promise the tag named a link at all — Windows sets the same bit for
        deduplication stubs, cloud placeholders and WSL entries, whose data is ordinary
        content. So a member whose data is present but is not a link buffer goes back to
        ``fallback_type`` and keeps that content: the bytes are what we know, the link
        type is what we inferred, and discarding the former for the latter would cost
        the caller a readable member.

        That trade only pays when ``fallback_type`` is a FILE. Re-typing to DIRECTORY
        buys nothing and costs twice over: :meth:`open` refuses a directory, so the data
        this exists to preserve becomes unreachable anyway, and the entry has already
        lost the trailing slash that made it a directory in the first place (the backend
        suppresses that rename's diagnostic because a *link* stored with the directory
        convention is the format's own spelling). A directory-shaped entry therefore
        stays a targetless link, which is what the archive said it was.

        A member with no data at all has nothing to reinterpret and stays a link with no
        target. That is the case every Windows archiver actually produces for a junction:
        7-Zip writes no data for the directory reparse point that every junction is, so
        the target and the tag are both simply gone, and a member whose target we
        invented would be worse than one that says it has none.
        """
        listed_as = member.type
        try:
            self._apply_parsed_reparse_data(
                member, data, fallback_type=fallback_type, member_id=member_id
            )
        except BaseException:
            member.type = listed_as
            raise
        member._link_target_resolved = True

    def _apply_parsed_reparse_data(
        self,
        member: ArchiveMember,
        data: bytes,
        *,
        fallback_type: MemberType,
        member_id: int | None,
    ) -> None:
        """What :meth:`_apply_reparse_data` sets and reports, before the lookup is
        marked done."""
        parsed = parse_reparse_data(data)
        if parsed is not None and parsed.is_junction:
            # The tag is the buffer's first field, so a junction is established as soon
            # as the buffer parses — independently of whether a target came out of it.
            member.extra[EXTRA_IS_JUNCTION] = True
        if parsed is not None and parsed.target:
            # Held to the same cap as a plain target. Measured in UTF-8, the form every
            # other data-stored target arrives in, since the buffer's UTF-16 byte count
            # is not what a POSIX path limit is written against.
            encoded_size = len(parsed.target.encode("utf-8", errors="surrogatepass"))
            if encoded_size > MAX_LINK_TARGET_BYTES:
                self._emit_link_target_too_long(member, member_id=member_id)
                return
            member.link_target = parsed.target
            return

        # `data` may be only the prefix `_read_link_target_data` read, so the message
        # names the size the archive declares for the member instead. Without one, all
        # it can say is that there are at least this many bytes.
        data_size = (
            str(member.size) if member.size is not None else f"at least {len(data)}"
        )
        if parsed is None and data and fallback_type is not MemberType.DIRECTORY:
            member.type = fallback_type
            if (
                fallback_type is MemberType.FILE
                and EXTRA_SPECIAL_FILE_TYPE in member.extra
            ):
                # The entry's mode named a device, FIFO or socket and it was typed a
                # link provisionally, so the backend's own emit (gated on FILE while
                # the member is typed) did not run. It is a data-bearing FILE from
                # here, and every one of those reports the advisory with the key.
                self._emit_special_file_has_data(
                    member,
                    member_id if member_id is not None else member._member_id,
                )
            reason = "reparse_data_unrecognized"
            message = (
                f"{quoted(member.name)} is flagged as a Windows reparse point, but its "
                f"{data_size} bytes of data are not a symlink or junction buffer; "
                f"presenting it as a {fallback_type.value} with that data as its content."
            )
        elif parsed is None and data:
            reason = "reparse_data_unrecognized"
            message = (
                f"{quoted(member.name)} is flagged as a Windows reparse point, but its "
                f"{data_size} bytes of data are not a symlink or junction buffer; "
                f"it is stored as a directory, whose content is not readable either "
                f"way, so it stays a link with no target."
            )
        else:
            if not data:
                detail = "the writer stored no reparse data for it"
                reason = "reparse_data_absent"
            else:
                detail = "its reparse data names no target"
                reason = "reparse_data_nameless"
            message = (
                f"Cannot read the link target of {quoted(member.name)}: {detail}; "
                f"leaving link_target unset."
            )
        # Every branch above is the archive recording no target: no data, a buffer that
        # names nothing, or bytes that are not a link buffer at all. None of them is a
        # target this reader merely failed to reach.
        self._emit_link_target_unavailable(
            member,
            reason=reason,
            message=message,
            target_in_archive=False,
            member_id=member_id,
        )

    # --- The name index and link resolution -------------------------------------------

    def _index_member_name(self, member: ArchiveMember) -> None:
        """Add ``member`` to ``_listed_by_name`` under its name, after any member
        listed under it before."""
        index = self._listed_by_name
        held = index.get(member.name)
        if held is None:
            index[member.name] = member
        elif isinstance(held, list):
            held.append(member)
        else:
            index[member.name] = [held, member]

    def _unindex_members(self, name: str, gone: AbstractSet[int]) -> None:
        """Take the members whose ``id()`` is in ``gone`` out of ``name``'s entry.

        By identity: a duplicate can compare equal to the member being removed. ``gone``
        is a set so that one pass over a long entry stays linear.
        """
        index = self._listed_by_name
        held = index.get(name)
        if held is None:
            return
        if not isinstance(held, list):
            if id(held) in gone:
                del index[name]
            return
        kept = [m for m in held if id(m) not in gone]
        if len(kept) == len(held):
            return
        if not kept:
            del index[name]
        elif len(kept) == 1:
            index[name] = kept[0]
        else:
            index[name] = kept

    def _listed_named(self, name: str) -> Sequence[ArchiveMember]:
        """The members listed so far under exactly ``name``, in listing order.

        Read-only, and only until the index next changes: for a duplicated name it is
        the index's own list.
        """
        held = self._listed_by_name.get(name)
        if held is None:
            return ()
        if isinstance(held, list):
            return held
        return (held,)

    def _last_by_exact_name(self, name: str) -> ArchiveMember | None:
        """The current member listed last under exactly ``name``, which a lookup by
        name returns, or ``None``; the member listed last when none is current.

        The last one listed is current, except where the archive's index orders the
        copies of a name in another order than the listing: a ZIP whose directory is
        not in data order marks them as its directory says
        (``ZipReader._reordered_members``)."""
        held = self._listed_by_name.get(name)
        if isinstance(held, list):
            for member in reversed(held):
                if member.is_current:
                    return member
            return held[-1]
        return held

    def _find_link_target(
        self, member: ArchiveMember, *, before_id: int | None = None
    ) -> ArchiveMember | None:
        """The member ``member``'s link target refers to, or ``None`` if not present.

        Resolves the stored target string to an archive-namespace name first (a symlink
        target is relative to the link's own directory — see
        :func:`resolve_link_target_name`), then looks it up in the name index;
        directory members carry a trailing ``/`` in their names, so both forms are
        tried. With ``before_id``, only members listed before that id count.

        A symlink takes the current entry of the bare name (``_last_by_exact_name``),
        then of the ``/`` spelling.

        A hard link is always bounded by its own id, so a caller passes no other
        ``before_id`` for one. It takes the latest entry listed before itself, across
        both spellings, and never one listed after it, in any format or mode: a hard
        link names a file already archived. ``tar(1)`` and ``unrar`` extract one by
        linking to what they have already written, and ``unrar`` fails a link whose
        target comes later ("You need to unpack the link target first"). The other
        formats store no hard-link record. A backward answer also never changes as a
        streaming walk lists more members, so it can be memoized.
        """
        if not member.link_target:
            return None
        target_name = resolve_link_target_name(
            member.name, member.link_target, member.type
        )
        if target_name is None:
            return None
        hardlink = member.type == MemberType.HARDLINK
        if hardlink:
            assert before_id is None or before_id == member._member_id
            before_id = member._member_id
            if before_id is None:
                return None
        if before_id is None:
            for name in link_target_name_keys(target_name):
                last = self._last_by_exact_name(name)
                if last is not None:
                    return last
            return None
        best: ArchiveMember | None = None
        best_id = -1
        for name in link_target_name_keys(target_name):
            for candidate in reversed(self._listed_named(name)):
                candidate_id = candidate._member_id
                if candidate_id is None or candidate_id >= before_id:
                    continue
                if not hardlink:
                    return candidate
                if candidate_id > best_id:
                    best, best_id = candidate, candidate_id
                break
        return best

    def _hardlink_direct_target(self, member: ArchiveMember) -> ArchiveMember | None:
        """The member a HARDLINK names, before following any link.

        Extraction uses it to tell a hard link to a symlink from one to a file, which
        ``link_target_member`` (the end of the chain) cannot.
        """
        if member.type is not MemberType.HARDLINK:
            return None
        return self._find_link_target(member)

    def _resolve_link(
        self,
        member: ArchiveMember,
        terminals: dict[int, ArchiveMember | None],
    ) -> None:
        """Resolve link_target to the fully dereferenced link_target_member.

        ``terminals`` memoizes, by ``_member_id``, where a walk from each link ends:
        the terminal member, or ``None`` for a cycle or a dead end. A walk depends only
        on the node it is at (the hardlink lookup keys off that node's own id, not the
        member the walk started from), so every link on a path shares the path's
        terminal. Recording it for all of them makes finalizing N chained links O(N)
        instead of O(N²).

        A cycle or dead end leaves ``link_target_member`` unset. A pass may have stamped
        a member before this one (:meth:`_link_progressive_member`). In random access
        that value is cleared here, since a later member of the same name replaced what
        it was resolved through. A streaming reader keeps it: its links resolve to the
        latest member seen so far. None of this is an error:
        :meth:`_open_with_link_follow` is where a read of an unresolved link raises.
        """
        path: list[int] = []
        on_path: set[int] = set()
        current = member
        terminal: ArchiveMember | None
        while True:
            if not (current.is_link and current.link_target):
                terminal = current
                break
            member_id = current._member_id
            if member_id is None:
                terminal = None
                break
            if member_id in terminals:
                terminal = terminals[member_id]
                break
            if member_id in on_path:
                # Cycle detected; leave link_target_member unset (None).
                terminal = None
                break
            path.append(member_id)
            on_path.add(member_id)
            target = self._find_link_target(current)
            if target is None:
                terminal = None
                break
            current = target

        for member_id in path:
            terminals[member_id] = terminal
        if terminal is not None and terminal is not member:
            member.link_target_member = terminal
        elif terminal is None and not self._streaming:
            member.link_target_member = None

    def _finalize_pass_links(self, *, error: ArchiveyError | None = None) -> None:
        """Resolve all links after a forward pass reaches EOF or terminal damage."""
        if self._materialized is not None:
            return
        # Also ends a random-access reader's stream_members() pass (TAR's one-pass
        # walk, and the 7z and solid RAR passes over ``_listed_members()``), which
        # opens no child scope either. The pass has the reader to itself, so no
        # members() call can be publishing now; the election is kept as a defence,
        # and if it is lost this publishes nothing.
        if not self._state.begin_materialization():
            return
        try:
            self._finalize_and_publish(error, child_scope=False)
            self._state.complete_materialization()
        except BaseException:
            self._materialized = None
            self._state.fail_materialization()
            raise

    def _link_progressive_member(self, member: ArchiveMember) -> None:
        """Point a link the pass is about to yield at a member the pass already passed.

        Only earlier members count, as if the list ended here: a peek into an upfront
        index can have walked past this member already, and a target found among later
        members is for finalization to set, not this yield.
        """
        if not member.is_link or member.link_target_member is not None:
            return
        member_id = member._member_id
        if member_id is None:
            return
        target = self._find_link_target(member, before_id=member_id)
        if target is not None and target is not member:
            if target.is_link:
                target = target.link_target_member
            if target is not None:
                member.link_target_member = target

    # --- A streaming reader's single forward pass -------------------------------------

    def _begin_forward_pass(self) -> Iterator[ArchiveMember]:
        """Return the shared instance-held progressive pass, creating it if needed.

        A reader with an upfront list drains its walk first (:meth:`_walk_ahead`), so
        the pass pins the whole index before its first member (:meth:`_pin_pass`)."""
        if self._progressive_gen is None:
            if self._MEMBER_LIST_UPFRONT:
                self._walk_ahead()
            self._progressive_gen = _ProgressivePassIterator(self)
        return self._progressive_gen

    def _built_report(self) -> MemberListReport | None:
        """The member-list report that exists without reading anything, or ``None``.

        The published, link-resolved report if there is one; else, on a reader with an
        upfront list whose walk has ended, the index-only report of what it listed (the
        one :meth:`_members_report_if_available` builds), kept apart from
        ``_materialized`` because its link targets may not be read yet. ``None`` when
        neither exists, or when a listing limit stands in the way (a limit is never
        stored on a report). Both reports are published once and only picked here,
        by reference: it reads plain attributes and builds nothing, so a pass can pin
        it at any point (:meth:`_pin_pass`), and admission picks it under the state
        lock (``ReaderState.acquire_pass``).
        """
        materialized = self._materialized
        if materialized is not None:
            try:
                self._listing_tracker.assert_within_limits()
            except ResourceLimitError:
                return None
            return materialized.report
        if (
            not self._MEMBER_LIST_UPFRONT
            or not self._walk_done
            or self._walk_failure is not None
        ):
            return None
        return self._index_report

    def _acquire_pass(self, name: str, kind: PassKind) -> OperationToken:
        """Take the pass token for ``name``, pinning what is built at admission."""
        return self._state.acquire_pass(name, kind, self._built_report)

    def _pin_pass(self, token: OperationToken) -> None:
        """Pin what the pass's startup built, before its first member: what
        ``members_report_if_available()`` answers until the pass ends."""
        self._state.pin_report(token, self._built_report())

    def _pass_totals_report(self) -> MemberListReport | None:
        """``members_report_if_available()`` for the pass this thread runs: the
        extraction coordinator's progress totals, taken inside its ``extract_all()``
        pass. Builds the index-only report as a peek outside a pass does (the peek
        inside one reads nothing), then pins it for the rest of the pass."""
        report = self._members_report_if_available()
        self._state.pin_owner_report(self._built_report())
        return report

    def _guard_forward_pass_entry(self, op: str) -> None:
        """Refuse ``op`` once a streaming reader's one forward pass has started."""
        if self._streaming and self._forward_pass_started:
            raise ArchiveyUsageError(
                f"{op} is not available after a streaming reader's forward pass has "
                f"started. Call members_report() to finish the pass and get the member "
                f"list, or members_report_if_available() for an index-only peek.",
            )

    def _enter_forward_pass(self, op: str) -> None:
        """Start a streaming reader's one forward pass for ``op``, or refuse it."""
        self._guard_forward_pass_entry(op)
        self._forward_pass_started = True

    def _unread_member_has_data(
        self, member: ArchiveMember, stream: ReadableStream
    ) -> bool:
        """Whether the data of ``member``, which the walk is at and nobody reads, has
        a byte; reading to its end when it has none, so its checks run there
        (``ExtractionCoordinator._verify_unstaged``). A reader whose first byte can
        cost far more than the byte overrides it (the ZIP forward pass)."""
        return bool(stream.read(1))

    # --- Public API: archive-level facts ----------------------------------------------

    def _require_random_access(self, op: str) -> None:
        """Raise ``ArchiveyUsageError`` if ``op`` (a random-access or
        full-materialization operation) is not allowed on this reader.

        A ``streaming=True`` reader is forward-only: only a single pass of
        ``__iter__``/``stream_members`` (or one ``extract_all``) is allowed. This is
        uniform and format-independent — it does **not** depend on whether a backend
        happens to have an index loaded. The message names the route that fits
        ``op``: for member data (``get()``, ``open()``/``read()``), iterate
        :meth:`stream_members` and read each stream as the pass reaches it; for the
        listing (``members()``), use :meth:`members_report`, iterate
        :meth:`stream_members`, or peek with :meth:`members_report_if_available`.
        """
        self._state.require_open(op)
        if self._streaming:
            if op == "members()":
                advice = (
                    "Call members_report() for the member list (it uses up the "
                    "forward pass; raise report.error for complete-or-raise), "
                    "iterate stream_members() and ignore the streams, or call "
                    "members_report_if_available() for an index-only peek."
                )
            else:
                advice = (
                    "Iterate stream_members() and read each member's stream as the "
                    "pass reaches it."
                )
            raise ArchiveyUsageError(
                f"{op} is not available on a streaming (forward-only) reader. {advice}",
            )

    @property
    @override
    def format(self) -> ArchiveFormat:
        self._state.require_open("format")
        return self._format

    @property
    @override
    def format_info(self) -> FormatInfo | None:
        self._state.require_open("format_info")
        return self._format_info

    @property
    @override
    def info(self) -> ArchiveInfo:
        return self._archive_info("info")

    def _archive_info(self, op: str) -> ArchiveInfo:
        """``info``: live, and published for ``cost`` and callbacks, or the
        published snapshot inside a callback of the reader's own call.

        A live call is counted (``ReaderState.enter_info``): a ``close()`` meanwhile
        returns at once, the backend stays open until the call is out, and the call
        then raises the closed error. Inside a callback it answers the last published
        ``ArchiveInfo`` and enters no backend code: the call that ran the callback may
        hold a plugin's handle lock. With nothing published yet, a reader whose
        ``_get_archive_info()`` takes no lock answers live there
        (:meth:`_info_unpublished_in_callback`); a plugin adapter raises the failure
        that kept its first ``info`` from being published.
        """
        token = self._state.enter_info(op)
        if token is None:
            snapshot = self._info_snapshot
            if snapshot is None:
                snapshot = self._info_snapshot = self._info_unpublished_in_callback()
            return snapshot
        try:
            info = self._get_archive_info()
            self._info_snapshot = info
            self._state.check_open(op)
            return info
        finally:
            self._state.release_worker(token)

    def _info_unpublished_in_callback(self) -> ArchiveInfo:
        """``info`` inside a callback when nothing is published. The built-in
        readers' ``_get_archive_info()`` takes no lock, so it answers live; a reader
        whose does (a plugin adapter) overrides this."""
        return self._get_archive_info()

    @property
    @override
    def cost(self) -> CostReceipt:
        self._state.require_open("cost")
        return self._cost_receipt()

    def _note_reader_backend(self, format: ArchiveFormat) -> None:
        """Record the format reader in :attr:`backends_used`. A plugin adapter records
        its plugin instead; a reader built on a package adds it."""
        self._usage.note_backend("reader", "archivey", format.display_name)

    @property
    @override
    def backends_used(self) -> tuple[BackendUse, ...]:
        return self._usage.backends()

    def _cost_receipt(self) -> CostReceipt:
        """``ArchiveInfo.cost``, from the published ``info`` (live when nothing is
        published yet), so ``cost`` and ``info.cost`` agree; overridden as
        :meth:`_archive_comment` is."""
        snapshot = self._info_snapshot
        if snapshot is not None:
            return snapshot.cost
        return self._archive_info("cost").cost

    @property
    @override
    def diagnostics(self) -> DiagnosticSummary:
        """Fresh immutable cumulative snapshot of diagnostics for this reader."""
        self._state.require_open("diagnostics")
        return self._diagnostics_collector.snapshot()

    # --- Compressed sources: sizes and the outer codec stream -------------------------

    @property
    def compressed_source_size(self) -> int | None:
        """Byte size of the archive's source when cheaply knowable, else ``None``.

        The denominator for extraction's archive-wide decompression-ratio guard (see
        ``dev-docs/topics/extraction.md`` §6): for zip/7z/rar/compressed-tar the source
        size *is* the compressed size, and for a plain tar or other uncompressed
        container the resulting ~1:1 ratio simply never trips the guard. Cheap only —
        see ``source_byte_size``: path ``stat``, a ``size`` attribute on a seekable
        source or on an archivey member stream (enabling nested archives), a
        ``try_get_size()`` index scan, or a ``SEEK_END`` probe restricted to provably
        O(1) types (never a decompressor). Backends record their source in
        ``self._source``; readers without one (directory) or with an unknowable source
        report ``None``.

        A caller's **non-seekable** stream reports ``None`` even when it has a ``size``
        attribute: that is the caller's claim, and a pipe has no end to check it
        against. An inflated claim would make the static ratio unreachable and, as the
        complement below, switch off the live counter too. A member stream of another
        archive keeps its ``size`` whether it seeks or not
        (``ArchiveSource.seek_is_expensive`` marks it). That ``size`` is the length the
        container declares, and the container is untrusted input as well: a member
        shorter than its declaration is refused by the container's end-of-member check
        only after its payload is decoded, so for a nested archive ``max_extracted_bytes``
        is the bound that holds.
        """
        self._state.require_open("compressed_source_size")
        return self._trusted_source_size()

    def _trusted_source_size(self) -> int | None:
        """The source's size hint when it may be the ratio denominator, else ``None``.

        The one answer ``compressed_source_size`` reports and ``_wrap_compressed_input``
        complements. A seekable source's hint counts, and so does a member stream's
        declared length (``seek_is_expensive``), itself unchecked until the member ends.
        A caller's non-seekable stream's ``size`` does not.

        A reader inside another one (``ReaderContext.open_nested``) answers with the
        outermost archive's: every level of a nest is held to ``max_ratio`` of the
        compressed bytes the caller handed over, so a nest of ``n`` levels decodes at
        most ``n`` times that ratio in all, and not the ratio to the ``n``-th power.
        """
        outer = self._nest_outer
        if outer is not None:
            return outer._trusted_source_size()
        src = self._source
        if src is None:
            return None
        if src.seekable() or src.seek_is_expensive:
            return src.size_hint
        return None

    @property
    def compressed_bytes_consumed(self) -> int | None:
        """Running count of compressed bytes pulled from the archive's outer source so far,
        or ``None`` when nothing is being counted.

        The **live** denominator for extraction's archive-wide decompression-ratio guard
        (see ``dev-docs/topics/extraction.md`` §6), used when ``compressed_source_size``
        is ``None`` — a compressed archive whose source size is not cheaply knowable (a
        non-seekable pipe, with or without a ``size`` attribute, or a seekable stream
        that is neither a whitelisted O(1)-seek type nor ``.size``-advertising). A
        backend that decompresses a *stream* source wraps it in a ``CountingReader`` and
        records it here; readers with a knowable source size (a path, a sizable stream)
        leave it ``None`` and rely on the cheaper static ratio instead. An uncompressed
        container read straight from a pipe (a plain TAR, a ZIP, a sequential format
        such as CPIO or ar) has no such counter: the bytes its source has taken from the
        pipe stand in (:attr:`ArchiveSource.bytes_pulled`), so its reads and its
        extraction are held to the ratio as well. Read from a seekable stream of unknown
        size, the furthest offset the source has reached stands in
        (:attr:`ArchiveSource.bytes_reached`).
        """
        self._state.require_open("compressed_bytes_consumed")
        consumed = self._live_consumed()
        return consumed() if consumed is not None else None

    def _live_consumed(self) -> Callable[[], int] | None:
        """The live ratio denominator as a callable, or ``None`` when the static one
        (:meth:`_trusted_source_size`) applies or nothing can be counted.

        The codec input counter when a backend installed one
        (:meth:`_wrap_compressed_input`); otherwise, for a source with no trusted size,
        the bytes the source has taken from a pipe, or the furthest offset it has
        reached when it can seek. The pipe's count and the codec's count the same
        forward-only bytes, so a guard built before a backend installs its counter loses
        nothing by keeping the source's count. The furthest offset counts a byte read
        again once, so it never passes the archive's size.

        A reader inside another one answers with the outermost archive's, as
        :meth:`_trusted_source_size` does.
        """
        outer = self._nest_outer
        if outer is not None:
            return outer._live_consumed()
        counter = self._compressed_input_counter
        if counter is not None:
            return lambda: counter.bytes_read
        source = self._source
        if source is None or self._trusted_source_size() is not None:
            return None
        if source.seekable():
            # A directory source has no stream to count.
            if source.bytes_reached is None:
                return None
            return lambda: source.bytes_reached or 0
        if source.bytes_pulled is None:
            return None
        return lambda: source.bytes_pulled or 0

    def _wrap_compressed_input(self, source: BinaryIO) -> BinaryIO:
        """Wrap a stream source **whose byte size is not cheaply knowable** in a
        ``CountingReader`` (recorded for the live decompression-ratio guard) and return the
        wrapper; return the source unchanged for a path or a sizable stream, whose static
        archive-wide ratio applies instead — exactly the complement of
        ``compressed_source_size``, so one of the two denominators is always available for
        a compressed source. A compressed backend that decompresses a stream source calls
        this on the raw source before handing it to the codec layer, so
        ``compressed_bytes_consumed`` tracks what the decompressor pulls.

        For a *seekable* unsizable source the codec layer may seek and re-read (an index
        scan, an accelerator); re-read bytes are counted again, which only ever inflates
        the denominator — the guard gets weaker, never a false positive.
        """
        # Asked of the reader's source the way ``compressed_source_size`` asks it, so the
        # two stay complements; ``source`` may be a view over it.
        known = (
            self._trusted_source_size()
            if self._source is not None
            else source_byte_size(source)
        )
        if known is None:
            counter = CountingReader(source)
            self._compressed_input_counter = counter
            return counter
        return source

    def _codec_input(
        self, source: ArchiveSource, *, track_seeks: bool = False
    ) -> BinaryIO:
        """What a codec decodes from the stream ``source``: :meth:`_wrap_compressed_input`
        of it, with the seek counter (:meth:`_track_source_seeks`) when ``track_seeks``.

        On a source that cannot seek, the codec reads what has arrived
        (:meth:`ArchiveSource.arrived_view`), and each of its reads makes one read of
        the source (:class:`OneReadEachStream`). A codec asks for a 64 KiB feed, and a
        full-count read of it would wait for a writer that keeps a pipe open. Every
        decoder reads until ``b""``, so a feed split at any byte gives the same output
        and the same verdict.
        """
        if source.seekable():
            counted = self._wrap_compressed_input(source)
            return self._track_source_seeks(counted) if track_seeks else counted
        counted = self._wrap_compressed_input(cast("BinaryIO", source.arrived_view()))
        if track_seeks:
            counted = self._track_source_seeks(counted)
        # Outermost, so the codec's buffering takes it as it is and puts no
        # full-count BufferedReader in front of it (ensure_bufferedio).
        return OneReadEachStream(counted)

    def _open_outer_codec_stream(
        self,
        source: ArchiveSource,
        stream_format: StreamFormat,
        streaming: bool,
        *,
        member_streams: MemberStreams,
    ) -> BinaryIO:
        """The decoded bytes of an archive inside a compression stream (a ``.tar.gz``,
        or a sequential format-API format's ``.cpio.xz``): archivey's codec stream over
        ``source``, which the caller closes.

        A file goes to the codec as its path, as for a bare compressed file: the codec
        opens its own handle and may use path-only accelerators, and the static ratio
        applies because the size is known. A stream whose size is not known is counted
        (:meth:`_codec_input`), so the live decompression-ratio guard can see the
        compressed bytes consumed. The codec stream is the whole file, so bytes after
        its end are reported, as bytes after an archive's own end are.

        Listing such an archive decodes all of it, so the decoded stream is held to
        ``decoder_limits.max_ratio`` of the archive's size (:class:`DecodeRatioGuard`)
        in every use, not only in ``extract_all``.
        """
        # Imported here: the codec layer imports reader-side modules at load.
        from archivey.internal.streams.codecs import (
            codec_for_stream_format,
            open_codec_stream,
        )

        codec = codec_for_stream_format(stream_format)
        codec_source: str | BinaryIO
        if source.codec_path is not None:
            codec_source = str(source.codec_path)
        else:
            codec_source = self._codec_input(source, track_seeks=True)
        decoded = open_codec_stream(
            codec,
            codec_source,
            config=self._outer_codec_config(source, streaming, member_streams),
            stamp=lambda exc: self._stamp_error_context(exc),
            collector=self._diagnostics_collector,
            # Random access reads it only through views. A read seeks the shared
            # handle when it is not already there, and one such seek is enough to
            # mark the stream rewound. A repeated verdict would drop the prefix of the
            # read that reaches the damage; each member stream repeats its own.
            repeat_verdict=streaming,
        )
        return self._codec_stage(decoded)

    def _outer_codec_config(
        self, source: ArchiveSource, streaming: bool, member_streams: MemberStreams
    ) -> StreamConfig:
        """The stream config of the archive's own codec stream
        (:meth:`_open_outer_codec_stream`), which a salvage walk's later stream
        segments decode with too."""
        from archivey.internal.config import stream_config_from_archivey

        return replace(
            stream_config_from_archivey(
                self._config,
                streaming=streaming,
                seekable=MemberStreams.SEEKABLE in member_streams,
                usage=self._usage,
            ),
            report_trailing_data=True,
            # Random access reads members after the listing has decoded past
            # them, so each read seeks back. Restart points let it resume near
            # the member and not decode again from the start. A streaming walk
            # never seeks back, so it keeps none.
            restart_points=not streaming,
            # The members are read through this stream, several small ones to
            # one read (the TAR walk reads ahead): a failing call that lost its
            # bytes would take whole members before the damage with it. So it
            # recovers them whatever the caller set.
            redecode_before_damage=True,
            source_origin=source.payload_origin,
        )

    def _codec_stage(
        self,
        decoded: BinaryIO,
        *,
        tally: ReadRatioTally | None = None,
        key: int = 0,
    ) -> BinaryIO:
        """``decoded``, a decode of the archive's own codec stream, as a decode stage:
        it draws every byte decoded, the headers and the members a walk skips too, so
        its members draw nothing more (``draw_budget=False``), and it is held to the
        archive-wide ratio. ``tally`` and ``key``: one of several such decodes whose
        bytes count toward one total (a salvage walk's stream segments)."""
        # Imported here: the codec layer imports reader-side modules at load.
        from archivey.internal.bomb_tracker import DecodeRatioGuard

        decoded = self._budget_drawn(decoded, stage=True)
        limits = self._ratio_limits()
        if limits.max_ratio is None:
            return decoded
        guard = DecodeRatioGuard(
            decoded,
            limits=limits,
            static_size=self._trusted_source_size(),
            consumed=self._live_consumed(),
            nest=self._nest,
            tally=tally,
            key=key,
        )
        self._codec_guard = weakref.ref(guard)
        return guard

    def _draw_stage_bytes(
        self, count: int, tally: ReadRatioTally, key: int, *, position: int
    ) -> None:
        """Count ``count`` bytes a listing decode produced outside any stream (a
        salvage search's trial decode) as :meth:`_codec_stage` counts a stream's:
        toward ``ListingLimits.max_decoded_bytes`` and, under ``tally`` and ``key``,
        which they bring to ``position``, the archive-wide ratio."""
        from archivey.internal.bomb_tracker import refuse_past_archive_ratio

        self._draw_listing_bytes(count)
        limits = self._ratio_limits()
        if limits.max_ratio is None:
            return
        refuse_past_archive_ratio(
            tally.advance(key, position),
            limits=limits,
            static_size=self._trusted_source_size(),
            consumed=self._live_consumed(),
            counted="the archive decoded",
            owner=self._nest.refusal_stamp,
        )

    def _draw_listing_bytes(self, count: int) -> None:
        """Count ``count`` bytes a listing decode produced toward
        ``ListingLimits.max_decoded_bytes`` alone: a salvage search decoded again what
        the archive-wide ratio counted before."""
        budget = self._stage_draws
        if budget is not None and not (
            isinstance(budget, NestDraws) and budget.max_decoded_bytes is None
        ):
            budget._check_bytes_left()
            budget._draw_bytes(count)

    # --- Public API: listing ----------------------------------------------------------

    @override
    def __iter__(self) -> MemberPass[ArchiveMember]:
        return MemberPassImpl(self._iter_pass())

    def _iter_pass(self) -> Generator[ArchiveMember, None, None]:
        """``iter(reader)``. A streaming reader yields its one forward pass as it walks.
        A random-access reader lists the archive first and yields that listing, then
        raises the damage the listing stopped at, if any."""
        self._state.require_open("__iter__")
        if self._streaming:
            token = self._acquire_pass("__iter__", PassKind.LIST)
            try:
                self._enter_forward_pass("__iter__")
                members = self._begin_forward_pass()
                self._pin_pass(token)
                for member in members:
                    # Suspended at the yield: this thread runs the caller's loop body,
                    # which is not re-entry (see OperationToken.suspended).
                    self._state.set_suspended(token, True)
                    try:
                        yield member
                    except BaseException:
                        # Not a finally calling resume(): on a reader closed meanwhile
                        # it raises, which would replace the caller's own exception.
                        # The success path unsuspends inside resume().
                        self._state.set_suspended(token, False)
                        raise
                    # close() may have closed the reader while the pass was suspended.
                    self._state.resume(token, "Iterating the reader")
            finally:
                self._state.release_pass(token)
            return
        # Random access: iteration just walks the already-published immutable member
        # snapshot, so it must NOT hold a reader-wide pass across consumption — that would
        # reject the common `for m in reader: reader.open(m)` idiom as overlap. Take a
        # token only around materialization, the one members() takes, then yield the
        # captured snapshot with none held so open()/get() inside the loop are admitted.
        if self._state.concurrent:
            worker = self._state.acquire_worker("__iter__")
            try:
                report = self._materialize_members().report
            finally:
                self._state.release_worker(worker)
        else:
            token = self._state.acquire_pass("__iter__")
            try:
                report = self._materialize_members().report
            finally:
                self._state.release_pass(token)
        yield from report.members
        self._raise_listing_error()

    @override
    def members(self) -> list[ArchiveMember]:
        self._require_random_access("members()")
        # Under CONCURRENT, first-touch materialization is coordinated via worker tokens
        # so overlapping members()/open()/get() share one build instead of rejecting.
        # Default readers keep an exclusive pass (single-owner materialization).
        if self._state.concurrent:
            token = self._state.acquire_worker("members")
            try:
                report = self._materialize_members().report
                self._raise_listing_error()
                return list(report.members)
            finally:
                self._state.release_worker(token)
        token = self._state.acquire_pass("members")
        try:
            # Return a shallow copy so callers cannot mutate the published cache container.
            report = self._materialize_members().report
            self._raise_listing_error()
            return list(report.members)
        finally:
            self._state.release_pass(token)

    @override
    def members_report(self) -> MemberListReport:
        return self._report_to_return(self._members_report())

    def _members_report(
        self, *, parent: OperationToken | None = None
    ) -> MemberListReport:
        """``members_report()``; with ``parent``, under a pass the caller holds
        (``verify_all()``), instead of a token of its own."""
        self._state.require_open("members_report()")
        if parent is not None:
            child = self._state.acquire_child(parent, "members_report")
            try:
                if not self._streaming:
                    return self._materialize_members().report
                return self._finish_forward_report()
            finally:
                self._state.release_pass(child)
        if not self._streaming:
            if self._state.concurrent:
                token = self._state.acquire_worker("members_report")
                try:
                    return self._materialize_members().report
                finally:
                    self._state.release_worker(token)
            token = self._state.acquire_pass("members_report")
            try:
                return self._materialize_members().report
            finally:
                self._state.release_pass(token)

        token = self._acquire_pass("members_report", PassKind.LIST)
        try:
            return self._finish_forward_report(token)
        finally:
            self._state.release_pass(token)

    def _finish_forward_report(
        self, token: OperationToken | None = None
    ) -> MemberListReport:
        """A streaming reader's report: the published one, or the rest of the forward
        pass walked to its end. ``token``, when given, pins what the startup built."""
        published = self._published_within_limits()
        if published is not None:
            return published.report
        self._forward_pass_started = True
        gen = self._begin_forward_pass()
        if token is not None:
            self._pin_pass(token)
        while True:
            try:
                next(gen)
            except StopIteration:
                break
            except CorruptionError as exc:
                if from_source_callback(exc):
                    # The caller's own stop (a diagnostic's delivery raised it), not
                    # damage that ends the listing.
                    raise
                assert self._materialized is not None
                break
        published = self._published_within_limits()
        assert published is not None
        return published.report

    @override
    def members_report_if_available(self) -> MemberListReport | None:
        """Return the member-list report if it is available **without scanning**, else
        ``None``. Safe to call on any reader (including a streaming one).

        Index-only: returns a materialized report after a completed forward pass, or the
        backend's upfront index when ``_MEMBER_LIST_UPFRONT`` is set. It never triggers
        a forward scan, never reads member data, and never consumes the forward pass.
        Link targets stored in member data (e.g. ZIP symlinks) may be unset; use
        :meth:`members` or :meth:`members_report` for a fully-resolved list. The members
        are the reader's own objects, the same ones every other listing method and pass
        returns, so a later ``members()`` fills those link fields in place.

        On an upfront index this drains the reader's one member walk, which reads no
        member data. A walk that ends in terminal archive damage is returned as the
        incomplete report (prefix plus ``error``), not raised. After a streaming pass
        stopped by a listing limit, ``None``, as on a reader with no index.

        While a pass is open (its loop body, a callback, or another thread), it answers
        the report the pass pinned when it started, or ``None``, and reads nothing.
        """
        token, pinned = self._state.acquire_peek("members_report_if_available()")
        if token is None:
            return self._report_to_return(pinned)
        # A worker token, as members() takes: it holds teardown back, so a close()
        # during the drain (from another thread, or from a callback of this call)
        # stops the drain at its next batch and never tears the walk down under it.
        try:
            return self._report_to_return(self._members_report_if_available())
        finally:
            self._state.release_worker(token)

    def _members_report_if_available(self) -> MemberListReport | None:
        published = self._published_within_limits()
        if published is not None:
            return published.report
        if not self._MEMBER_LIST_UPFRONT or isinstance(
            self._walk_failure, ResourceLimitError
        ):
            # A streaming pass stopped by a listing limit handed out a prefix it
            # cannot walk again, so there is no report without a scan, as on a
            # reader with no index. Any other failure still raises the poison. On a
            # reader with an upfront index a walk's ResourceLimitError is a listing
            # limit: the walks that raise other kinds (a decoder cap met finding a
            # bit-3 descriptor, from a pipe) belong to readers with no index.
            return None
        self._ensure_walked()
        materialized = self._materialized
        if materialized is not None:
            # Published while this call waited on another thread's materialization.
            return materialized.report
        return self._index_report

    @override
    def __contains__(self, member: object) -> bool:
        # Identity membership for ArchiveMembers: O(1), no scan, so it works in any
        # access mode. This method must exist even though it is a convenience — without
        # a __contains__, the `in` operator falls back to iterating __iter__, which
        # would silently consume a streaming reader's single forward pass (and compare
        # members by value). Strings are rejected: name lookup is get().
        self._state.require_open("__contains__")
        if isinstance(member, ArchiveMember):
            return member._archive_id == self._archive_id
        raise TypeError(
            f"'in <ArchiveReader>' tests whether an ArchiveMember belongs to this "
            f"reader (by identity); to look up a member by name use reader.get(name). "
            f"Got {type(member).__name__}.",
        )

    @override
    def get(
        self, name: str, default: ArchiveMember | None = None
    ) -> ArchiveMember | None:
        self._require_random_access("get()")
        # Without this a ``bytes`` name answered "absent" for a member that exists (a
        # wrong answer), and an ArchiveMember escaped as ``unhashable type``. ``open()``
        # refuses a ``bytes`` name the same way; it takes a member object, which get()
        # does not, because get() looks up by name.
        if not isinstance(name, str):
            raise _UsageTypeError(
                f"reader.get() takes a member name (str), but got "
                f"{describe_value(name)}."
            )
        token = self._state.acquire_worker("get")
        try:
            self._materialize_members()
            found = self._last_by_exact_name(name)
            if found is not None:
                self._judge_found_by_name(found)
                return found
            self._raise_listing_error()
            return default
        finally:
            self._state.release_worker(token)

    # --- Public API: open() and read() ------------------------------------------------

    @override
    def open(self, member: str | ArchiveMember) -> ArchiveStreamImpl:
        """Open member for reading. Follows symlinks.

        Without ``open_archive(concurrent_operations=True)``, at most one member stream may
        be live. With it, concurrent first-touch materialization is coordinated and
        concurrent ``open`` is supported. Positioning requires
        ``open_archive(seekable_members=True)``.
        """
        return self._open_public(member, hold_kept=True)

    def _open_public(
        self,
        member: str | ArchiveMember,
        *,
        hold_kept: bool,
        op: str = "open()/read()",
    ) -> ArchiveStreamImpl:
        """``open()``; ``hold_kept=False`` leaves out the layer that keeps decoded
        ranges (``open_nested`` puts its own above the stream). ``op`` names the call
        in a refusal."""
        self._require_random_access(op)
        token = self._state.acquire_worker("open")
        try:
            self._materialize_members()
            if isinstance(member, str):
                found = self._last_by_exact_name(member)
                if found is None:
                    self._raise_listing_error()
                    raise KeyError(f"Member {member!r} not found")
                self._judge_found_by_name(found)
                member = found
            else:
                # Checked before the identity comparison below, which reads a private
                # attribute: otherwise `open(0)` would fail with an AttributeError
                # naming `_archive_id`, a private field crossing the public boundary
                # in place of an answer. `in` raises TypeError here (a spec'd escape
                # for the operator protocol); this is an ordinary argument, so it
                # takes the usage error.
                if not isinstance(member, ArchiveMember):
                    raise _UsageTypeError(
                        f"reader.open() takes a member name (str) or an ArchiveMember "
                        f"yielded by this reader, but got {describe_value(member)}."
                    )
                # A member object must have been yielded by THIS reader (same identity rule
                # as `member in reader`). Without this check, a member from another archive
                # resolves against the wrong offsets/paths and can silently return the wrong
                # data (e.g. the directory backend would read whatever sits at the same
                # relative path under this reader's root).
                if member._archive_id != self._archive_id:
                    raise _UsageValueError(
                        f"Member {quoted(member.name)} does not belong to this reader; open a "
                        f"member yielded by this reader, or look it up by name with "
                        f"reader.get(name)."
                    )
            # A ``replace()`` copy opens as the member it stands for
            # (``_open_with_link_follow``): its read reports and errors name that one.
            own = self._level_member(member)
            if member._raw is None:
                # A copy, or one that was pickled, comes without the backend's handle.
                member._raw = own._raw
            if self._reports_member_read(own):
                # Before anything opens: under a policy that raises, this member's
                # open is refused and nothing was spawned for it.
                self._report_member_read(own)
            # Gate before spawn: ``_lazy_member_stream`` already registers first.
            # Reserve under the lock so two threads cannot both pass, then open,
            # then bind. A refused second open must not build a decompressor /
            # unrar process that is never registered.
            reservation = self._state.reserve_live_stream()
            bound = False
            stream: ArchiveStreamImpl | None = None
            # The solid run this open was judged against, once ``_note_solid_open``
            # holds it in flight; settled below, committed or dropped.
            judged: list[SolidRun] = []

            def before_open(target: ArchiveMember) -> None:
                if target is not own and self._reports_member_read(target):
                    # A link reads its target's data: what that read reports
                    # holds for it too.
                    self._report_member_read(target)
                run = self._solid_run(target)
                if run is not None:
                    self._note_solid_open(target, run)
                    judged.append(run)

            try:
                opened: list[ArchiveMember] = []
                # Before the member's open, which can decode its solid prefix at once
                # (a 7z folder that cannot seek): a policy that raises on
                # SOLID_OPEN_REDECOMPRESSES refuses the open before it decodes.
                stream = self._open_with_link_follow(
                    member,
                    visited=set(),
                    opened=opened,
                    before_open=before_open,
                )
                # The open succeeded: its run counts as decoded through the member's
                # end, or until the stream closes and says how far it got.
                if judged:
                    self._settle_solid_open(judged[0], decoded=True)
                    judged.clear()
                if hold_kept:
                    self._hold_kept_ranges(stream, member=opened[0])
                self._hold_to_ratio(stream, _data_owner(opened[0]), counted_as=member)
                stream._level.member = self._level_member(opened[0])
                stream._level.refresh = self._level_refresh_fn
                self._apply_recovery_level(stream)
                # An eager open may have proved the password already.
                stream._sync_member_level()
                registered = self._register_public_stream(stream, token=reservation)
                bound = True
                return registered
            finally:
                if not bound:
                    pending = sys.exception()
                    if judged:
                        # The open failed: see ``_settle_solid_open``.
                        self._settle_solid_open(judged[0], decoded=False)
                    if stream is not None:
                        try:
                            # open() owns the unbound stream: the reader's shutdown
                            # never sees it, so its close may not leave it to that.
                            stream._close_owned()
                        except Exception as close_exc:
                            # Don't replace the in-flight open/register error.
                            if pending is not None:
                                pending.add_note(
                                    "closing the unbound member stream also failed: "
                                    f"{close_exc}"
                                )
                            else:
                                raise
                    if self._state.release_reservation(reservation):
                        # True → last lease dropped. Today this is False: open()
                        # still holds a worker, so the reader lease remains. Honour
                        # the return so a future invariant break actually teardowns.
                        self._maybe_teardown()
        finally:
            self._state.release_worker(token)

    @override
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
    ) -> ArchiveReader:
        """Open the archive inside ``member`` (:meth:`ArchiveReader.open_nested`).

        ``open_archive(stream, parent=self)`` over ``open(member)``, with a layer
        between the two that keeps from the first byte what the member's decoder
        produces and serves every seek (:meth:`KeptRangesStream.for_nested`). The
        layer is the inner reader's source; the inner reader closes it when it closes
        (``_after_teardown``), which closes the member stream and gives the kept bytes
        back.
        """
        # Imported here: ``core`` imports the backends, which import this module.
        from archivey.core import (
            _check_open_arguments,
            _refuse_format_off_by_policy,
            open_archive,
        )
        from archivey.internal.streams.kept_ranges import KeptRangesStream

        call = "open_nested()"
        self._require_random_access(call)
        # Before the member opens: a refused call opens nothing (INV-14).
        nested_format = _check_open_arguments(
            format=format,
            streaming=streaming,
            pipe=False,
            seekable_members=seekable_members,
            concurrent_operations=concurrent_operations,
            config=config,
            on_diagnostic=on_diagnostic,
            on_source_read=on_source_read,
            source_read_step=source_read_step,
            parent=self,
            password=password,
        )
        if (
            nested_format is not None
            and nested_format.container is ContainerFormat.DIRECTORY
        ):
            # Wrong whatever the member holds: a member stream is never a directory.
            raise _UsageValueError(
                f"{call} cannot open a member as format={nested_format!r}: a member "
                "is never a directory. Pass the member's archive format, or None to "
                "auto-detect."
            )
        if nested_format is not None:
            # A format the policy turns off can never open, whatever the member holds.
            _refuse_format_off_by_policy(
                config if config is not None else self._config,
                nested_format,
                member if isinstance(member, str) else member.name,
            )

        def open_member() -> ArchiveStreamImpl:
            # Opened as under ``seekable_members=True``, whatever this reader was
            # opened with: a member stored as-is then seeks in place. A decoder built
            # for forward reads still cannot seek; the layer opens it again instead.
            token = _SEEK_FOR_NESTED.set(self)
            try:
                return self._open_public(member, hold_kept=False, op=call)
            finally:
                _SEEK_FOR_NESTED.reset(token)

        def needs_keeping() -> bool:
            # The member needs decoding (``_hold_kept_ranges``'s rule): the stream
            # reports a seek back as decoding again, the member is encrypted or
            # compressed, or a seek back in it decodes the archive stream again.
            handle = cast("ArchiveStreamImpl", source._inner)
            data_member = handle._level.member
            return (
                handle._rewind_warning is not None
                or (data_member is not None and _member_decodes(data_member))
                or _seek_back_decodes(handle)
            )

        source = KeptRangesStream.for_nested(
            open_member(),
            self._nest,
            open_member,
            needs_keeping,
            owner=self._diagnostics_collector,
        )
        try:
            inner = open_archive(
                source,
                format=format,
                streaming=streaming,
                seekable_members=seekable_members,
                concurrent_operations=concurrent_operations,
                password=password,
                config=config,
                on_diagnostic=on_diagnostic,
                on_source_read=on_source_read,
                source_read_step=source_read_step,
                parent=self,
            )
        except BaseException as exc:
            try:
                source.close()
            except Exception as close_exc:  # noqa: BLE001 - the open's error wins
                as_raised_to_caller(exc).add_note(
                    f"closing the member stream also failed: {close_exc}"
                )
            if isinstance(exc, Exception) and not self._state.lifecycle_is_open():
                # ``close()`` (another thread, or a callback of this call) closed
                # the member stream under the inner open: whatever that read raised,
                # the call stops as every call on a closed reader does.
                raise closed_reader_error(call) from exc
            raise

        def close_source() -> None:
            # A teardown hook must not raise; the inner reader has closed already.
            with contextlib.suppress(Exception):
                source.close()

        # One runtime class serves both access modes; the overloads narrow it.
        reader = cast("BaseArchiveReader", inner)
        reader._after_teardown.append(close_source)
        # By weak reference: a hook on ``reader`` that held ``reader`` would keep a
        # dropped, unclosed inner reader alive until the cyclic collector runs.
        reader_ref = weakref.ref(reader)

        def forget() -> None:
            dropped = reader_ref()
            if dropped is not None:
                self._forget_nested_reader(dropped)

        # Before the ``add``: once registered, ``close()`` on another thread can
        # tear the inner reader down, and teardown runs its hooks only once.
        reader._after_teardown.append(forget)
        # Closing this reader closes the inner one first (``_close_nested_readers``),
        # so a later call there raises even when the bytes it needs sit in a buffer
        # above the member stream (``io.DEFAULT_BUFFER_SIZE`` is 128 KiB from
        # Python 3.15).
        with self._nested_lock:
            self._nested_readers.add(reader)
        if not self._state.lifecycle_is_open():
            # ``close()`` on another thread marked this reader closed after this
            # call's admission; its drain may have run before the ``add``. Checked
            # after the ``add``: one of the two sees the other, so no inner reader
            # outlives this one.
            with contextlib.suppress(Exception):
                reader.close()
            raise closed_reader_error(call)
        return reader

    def _hold_kept_ranges(
        self, stream: ArchiveStreamImpl, *, member: ArchiveMember
    ) -> None:
        """Let a member stream ``open()`` returns keep what it decodes for seeking
        (``SpoolLimits.max_seek_bytes``, :mod:`~archivey.internal.streams.kept_ranges`).

        Only under ``seekable_members=True``, and only for a member that needs
        decoding: an encrypted one, one whose listed compression has a method other
        than ``STORED`` (a 7z folder's coders included), one whose backward seek
        the stream reports as decoding again (it carries a ``RewindWarning``), or one
        whose stream restarts a seek before its target (:func:`_seek_back_decodes`):
        a member of a compressed TAR, listed ``STORED``, is a slice of the decoded
        archive stream. Settled when the stream opens its inner, for a lazy one. A
        member stored as-is in an archive file is a slice of it and seeks for free.
        """
        nest = self._nest
        if not self._seek_declared() or nest.max_seek_bytes == 0:
            return
        from archivey.internal.streams.kept_ranges import KeptRangesStream

        decodes = _member_decodes(member)

        def keep(inner: BinaryIO) -> BinaryIO:
            if (
                stream._rewind_warning is None
                and not decodes
                and not _seek_back_decodes(inner)
            ):
                return inner
            return KeptRangesStream.for_nest(
                inner,
                nest,
                keep_from_start=False,
                owner=self._diagnostics_collector,
            )

        stream._hold_inner(keep)

    def _resource_usage(self) -> ResourceUsage:
        """How close this reader has come to each reader-lifetime limit so far."""
        return self._usage.snapshot()

    def _solid_run(self, member: ArchiveMember) -> SolidRun | None:
        """Where ``open(member)`` starts decoding, when it decodes a shared run.

        ``None`` (the default) when the open does not decode bytes of other members:
        a member of its own, or a backend that keeps one decoder position across opens
        (compressed TAR, whose backward seeks ``STREAM_REWIND_REDECOMPRESSES``
        reports). A backend whose open decodes the member's solid run (7z folders,
        solid RAR) returns that run. Must not decode: it reads the member's listed
        position, where a kept decoder stands, and at most the headers that show a
        restart point, whose read raises what the open's own reads would.
        """
        del member
        return None

    def _settle_solid_open(self, run: SolidRun, *, decoded: bool) -> None:
        """Take the open :meth:`_note_solid_open` judged against ``run`` off the
        in-flight ledger, into the run's record when ``decoded``, else dropped.

        An open that fails is not recorded. Most fail before decoding (a member the
        backend refuses, a wrong password: 7z raises ``EncryptionError`` from
        ``open()``), and recording them would make the next open of the run report a
        re-decode, or be refused under ``raise_on``, for bytes never decoded. One
        that fails after decoding part of its run (a 7z folder that cannot seek and
        hits damage) is not recorded either, so a later re-decode of that part goes
        unreported. That miss is accepted: it loses an advisory, where recording it
        could refuse an open.
        """
        with self._solid_decoded_lock:
            entries = self._solid_inflight[run.key]
            entries.remove(run)
            if not entries:
                del self._solid_inflight[run.key]
            if decoded:
                if run.reports_stop:
                    # The member's own bytes are not decoded yet, and may never be.
                    claim = (run.offset, run.offset + run.size)
                    self._solid_claims.setdefault(run.key, []).append(claim)
                    run = run._replace(size=0)
                self._solid_decoded.setdefault(run.key, _SolidDecoded()).add(run)

    def _solid_starts(self, key: Hashable, offset: int) -> set[int]:
        """Where the opens in flight of the member at ``offset`` in the run ``key`` were
        judged to start decoding (``SolidRun.start``)."""
        with self._solid_decoded_lock:
            runs = self._solid_inflight.get(key, ())
            return {run.start for run in runs if run.offset == offset}

    def _solid_open_stopped(
        self, key: Hashable, offset: int, end: int, position: int
    ) -> None:
        """A stream of the member at ``offset`` to ``end`` in the run ``key`` closed,
        with the member decoded through ``position``.

        Does nothing for a stream whose open was not settled as decoded: it failed, or
        nothing judged it.
        """
        with self._solid_decoded_lock:
            claims = self._solid_claims.get(key)
            if claims is None or (offset, end) not in claims:
                return
            claims.remove((offset, end))
            if not claims:
                del self._solid_claims[key]
            self._solid_decoded[key].decoded.add(offset, position)

    def _note_solid_open(self, member: ArchiveMember, run: SolidRun) -> None:
        """Report when an ``open()`` decodes again what an earlier open decoded.

        ``run`` is ``member``'s :meth:`_solid_run`. The open decodes the run from
        ``run.start`` through ``run.offset + run.size``. Per run the reader keeps what
        opens have decoded and what they skipped (:class:`_SolidDecoded`). This open
        decodes again the part of its skipped prefix that an earlier open decoded, plus
        the part of its own member an earlier open decoded and skipped. A
        member's own bytes do not count when the same member is read again, since a
        non-solid archive pays that too; the prefix it decodes again does.

        The first open that decodes anything again records
        ``SOLID_OPEN_REDECOMPRESSES``, logged at INFO on ``archivey.backends``: the
        caller may have chosen the pattern, and ``reader.cost`` and the ``open()``
        docstring already carry the cost. Every later one is passed to the policy only
        (``escalate_only``), so ``raise_on`` stops each such open. Called before the
        member is opened, so a refused open decodes nothing.

        The judgement counts the opens still in flight on the run, and the members of
        streams still open (``_solid_claims``), as decoded to the member's end, and
        puts this one among them in the same locked step, so two opens judged while
        neither has finished see each other, as they would see a finished one. The
        caller then settles it with :meth:`_settle_solid_open`: into the run's record
        once the open succeeded, dropped when it failed, or here when the policy
        refuses it.
        """
        with self._solid_decoded_lock:
            known = self._solid_decoded.get(run.key) or _SolidDecoded()
            inflight = self._solid_inflight.setdefault(run.key, [])
            claims = self._solid_claims.get(run.key, ())
            again = known.bytes_again(run, inflight, claims)
            inflight.append(run)
            if again <= 0:
                return
            first = not self._solid_redecode_reported
            self._solid_redecode_reported = True
        archive = self._archive_name or "(unnamed source)"
        message = (
            f"Archive {archive!r} is solid: opening {member.name!r} decoded again "
            f"{again} bytes an earlier open() on this reader had decoded, because it "
            "started its member's solid block over. Reading many members this way is "
            "quadratic in the block size; stream_members() decodes each block once."
        )
        context = SolidReopenContext(
            archive_name=self._archive_name,
            member_name=member.name,
            member_id=member._member_id,
            bytes_again=again,
        )
        collector = self._diagnostics_collector
        try:
            if first:
                collector.emit(
                    code=DiagnosticCode.SOLID_OPEN_REDECOMPRESSES,
                    message=message,
                    context=context,
                    logger=logger,
                )
            else:
                collector.escalate_only(
                    code=DiagnosticCode.SOLID_OPEN_REDECOMPRESSES,
                    message=message,
                    context=context,
                )
        except BaseException:
            # Refused: the open does not happen, so nothing is decoded.
            self._settle_solid_open(run, decoded=False)
            raise

    # --- Small members, read in one step ----------------------------------------------

    #: The largest member read whole in one step. A backend may take fewer.
    _SMALL_MEMBER_SIZE: ClassVar[int] = 64 * 1024
    #: What a backend's checks in :meth:`_small_member_data` prove of a member.
    _SMALL_MEMBER_LEVEL: ClassVar[Verification] = Verification.CHECKSUM

    def _small_member_data(self, member: ArchiveMember) -> bytes | None:
        """All the data of the small file ``member``, read and checked in one step, or
        ``None`` for the ordinary open to read it from the start.

        A shortcut and nothing else. It makes every check the ordinary open and read
        make, and returns the bytes only when all of them pass and the ordinary path
        would report nothing. On any doubt it returns ``None``, so results, errors and
        diagnostics are always the ordinary path's. It emits nothing itself.

        An error a read of the source raises is no doubt: it is raised as it is, and
        the caller translates it (:meth:`_whole_small_member`). One of a read that the
        ordinary path makes in its open is raised in a :class:`SmallMemberOpenError`.
        """
        return None

    def _small_members_supported(self) -> bool:
        """Whether this archive's members may be read by :meth:`_small_member_data`:
        the backend's part of :meth:`_reads_small_members_whole`."""
        return False

    @functools.cached_property
    def _reads_small_members_whole(self) -> bool:
        """Whether this reader reads small members in one step at all.

        Decided once, from what does not change after the open. Out are the readers
        whose member streams carry a layer the step has no place for: seekable
        streams, measurement counters, a cap on decoded bytes, archives in archives,
        an excluded method or package, and partial data on every error. So is a
        remote source, which plans its requests from the ordinary open's hints.
        """
        config = self._config
        return (
            not self._streaming
            and (self._source is None or not self._source.remote_sources)
            and self._nest_level == 0
            and self._decompressed_counter is None
            and self._nest.max_decoded_bytes is None
            and not self._state.seekable
            and not config.formats.exclude
            and config.formats.providers is None
            and config.recover_partial_data is not PartialDataRecovery.ALL
            and self._live_consumed() is None
            and self._small_members_supported()
        )

    def _small_member_stream(
        self,
        member: ArchiveMember,
        open_member: Callable[[ArchiveMember], MemberStreamParts] | None = None,
    ) -> SmallMemberStream | None:
        """A pass's stream for ``member`` that reads it in one step when it can, or
        ``None`` when ``member`` is not a small file of a reader that does."""
        if (
            member.type is not MemberType.FILE
            or member.size is None
            or member.size > self._SMALL_MEMBER_SIZE
            or not self._reads_small_members_whole
            or self._reports_member_read(member)
        ):
            return None
        return SmallMemberStream(
            self,
            member,
            functools.partial(
                self._lazy_member_stream, member, open_member, register=False
            ),
        )

    def _whole_small_member(
        self,
        member: ArchiveMember,
        *,
        hold_to_ratio: bool,
        stream: SmallMemberStream | None = None,
    ) -> bytes | None:
        """:meth:`_small_member_data`, counted toward the decode ratio and with the
        member's level raised; ``None`` also when a limit needs the ordinary path. An
        error of the source is raised by ``stream``, which keeps it, when a pass's
        stream reads."""
        if hold_to_ratio:
            assert member.size is not None
            one, _ = self._small_member_ratio_cap
            if member.size > one or member._member_id == self._size_unvouched:
                return None
        # Inside a scope of this reader's state, as every call of a member stream is, so
        # a callback under the read is refused what it is refused under those.
        scope = self._small_member_scope
        stack = self._diagnostics_collector.scope_stack()
        stack.append(scope)
        data: bytes | None = None
        failed: Exception | None = None
        in_open = False
        try:
            data = self._small_member_data(member)
        except SmallMemberOpenError as exc:
            failed, in_open = exc.error, True
        except Exception as exc:  # noqa: BLE001 - re-raised below, translated
            failed = exc
        finally:
            leave_scope(stack, scope)
        if failed is not None and self._state.lifecycle is LifecycleState.OPEN:
            # The source failed, which is no doubt about the data: reading again could
            # hide it.
            if stream is not None:
                stream._fail_as_ordinary(failed, in_open=in_open)
            self._raise_translated(failed, member.name)
        if data is None:
            return None
        if hold_to_ratio:
            assert member._member_id is not None
            _, cap = self._small_member_ratio_cap
            total = self._read_ratio_tally.try_advance(
                member._member_id, len(data), cap
            )
            if total is None:
                # The ordinary stream's guard reads it again and judges it.
                return None
            self._nest.report_pass(total)
        level = self._SMALL_MEMBER_LEVEL
        raise_member_level(member, level, level)
        return data

    @functools.cached_property
    def _small_member_scope(self) -> DiagnosticScope:
        """The scope of every one-step read: nothing is emitted in it, so one serves."""
        scope = self._diagnostics_collector.new_scope()
        scope.owner = self._state
        return scope

    @functools.cached_property
    def _small_member_ratio_cap(self) -> tuple[float, float]:
        """The size of one member, and the total of all members read, up to which no
        ratio rule can refuse a read (:meth:`_hold_to_ratio`)."""
        limits = self._ratio_limits()
        if limits.max_ratio is None:
            return math.inf, math.inf
        floor = limits.ratio_activation_threshold
        archive = self._trusted_source_size()
        if archive is None:
            return -1, -1
        return floor, max(floor, limits.max_ratio * archive)

    def _read_small_member(
        self, member: str | ArchiveMember, max_bytes: int | None
    ) -> bytes | None:
        """:meth:`read` in one step, or ``None`` for ``read`` to open the member: it is
        not a small file or is over ``max_bytes``, the listing has not run or ended on
        damage, another call or stream is in the way, or the data is in doubt."""
        if (
            self._materialized is None
            or self._walk_error is not None
            or self._state.lifecycle is not LifecycleState.OPEN
            or not self._reads_small_members_whole
        ):
            return None
        if isinstance(member, str):
            found = self._last_by_exact_name(member)
            if found is None:
                return None
            member = found
        elif not isinstance(member, ArchiveMember):
            return None
        index = member._member_id
        if (
            member.type is not MemberType.FILE
            or member.size is None
            or member.size > self._SMALL_MEMBER_SIZE
            or (max_bytes is not None and member.size > max_bytes)
            # Only the listed object itself, not a copy or another reader's member.
            or member._archive_id != self._archive_id
            or index is None
            or index >= len(self._listed)
            or self._listed[index] is not member
            or self._reports_member_read(member)
        ):
            return None
        state = self._state
        self._listing_tracker.assert_within_limits()
        token = state.acquire_worker("open")
        try:
            if state.live_stream_blocks_open():
                return None
            data = self._whole_small_member(member, hold_to_ratio=True)
            if data is not None:
                state.check_open("read()")
            return data
        finally:
            state.release_worker(token)

    def _open_with_link_follow(
        self,
        member: ArchiveMember,
        visited: set[int],
        opened: list[ArchiveMember] | None = None,
        before_open: Callable[[ArchiveMember], None] | None = None,
    ) -> ArchiveStreamImpl:
        """Open ``member``, following links hop by hop until a non-link member.

        ``opened``, when given, receives the member whose data the stream reads.
        ``before_open``, when given, is called with that member just before it is
        opened, and may raise to refuse the open.

        A loop, not recursion: an archive's chain can be longer than the interpreter's
        recursion limit, and ``RecursionError`` is outside the library's error contract.

        The cycle policy differs from :meth:`_resolve_link` on purpose. That one is
        listing bookkeeping and leaves ``link_target_member`` unset on a cycle or dead
        end; this one is a caller asking for bytes, so it raises
        ``LinkTargetNotFoundError`` (a ``ReadError``). Do not unify them.
        """
        current = member
        while current.type in (MemberType.SYMLINK, MemberType.HARDLINK):
            # Every hop is registered: ``open()`` refuses a member whose ``_archive_id``
            # is not this reader's, ``_register_member`` sets that id together with
            # ``_member_id``, and ``link_target_member`` / ``_find_link_target`` hand
            # back registered members.
            assert current._member_id is not None, current.name
            member_id = current._member_id
            if member_id in visited:
                raise LinkTargetNotFoundError(
                    "Link cycle detected",
                    reason=LinkTargetNotFoundReason.UNRESOLVED,
                    member_name=current.name,
                )
            visited.add(member_id)
            if current.link_target_member is not None:
                current = current.link_target_member
                continue
            if current.link_target is None:
                self._read_link_target_on_request(current)
            if current.link_target is None:
                raise LinkTargetNotFoundError(
                    "Link target is unknown",
                    reason=LinkTargetNotFoundReason.NOT_RECORDED
                    if current.link_target_unrecorded
                    else LinkTargetNotFoundReason.UNREADABLE,
                    member_name=current.name,
                )
            # open() materializes first: a half-walked index must never answer a lookup.
            assert self._materialized is not None
            target = self._find_link_target(current)
            if target is None:
                raise LinkTargetNotFoundError(
                    "Link target not found in archive",
                    reason=LinkTargetNotFoundReason.UNRESOLVED,
                    member_name=current.name,
                    link_target=current.link_target,
                )
            current = target
        # A tombstone and a special entry are refused by type: there is nothing to
        # deliver for them even where a header declares a size. A directory is
        # refused by data: it has none unless its header declares some, and one that
        # does (``MEMBER_DATA_IGNORED`` reported it at listing, in ZIP, TAR
        # and RAR) opens here. ``stream_members()`` decides by ``pass_has_data``,
        # which says where the two differ; extraction creates the directory and does
        # not write the bytes. Both messages end in "(not a file)", which ``archivey
        # test`` classifies by.
        if current.type in (MemberType.ANTI, MemberType.OTHER):
            raise _UsageValueError(
                f"Cannot open member {quoted(current.name)}: type is "
                f"{current.type.value!r} (not a file)",
                refused_member_type=current.type,
            )
        if current.type is MemberType.DIRECTORY and not current.size:
            raise _UsageValueError(
                f"Cannot open member {quoted(current.name)}: directory entry "
                "declares no data (not a file)",
                refused_member_type=current.type,
            )
        # The listed member a ``replace()`` copy stands for: backends keep per-member
        # state keyed by their own member objects (RAR's solid runs, dictionary costs
        # and synthetic files), and a late size the read fills goes on the listed
        # member, never on the copy (``ArchiveMember.replace``). After the refusals
        # above, which judge and name the member the caller passed.
        current = self._level_member(current)
        if opened is not None:
            opened.append(current)
        if before_open is not None:
            before_open(current)
        return self._open_member_handle(current)

    @override
    def read(
        self, member: str | ArchiveMember, *, max_bytes: int | None = None
    ) -> bytes:
        """Read member data as bytes, raising when it is over ``max_bytes``."""
        if max_bytes is not None:
            check_byte_cap(max_bytes, call="read(max_bytes=)")
        data = self._read_small_member(member, max_bytes)
        if data is not None:
            return data
        f = self.open(member)
        # Not ``with``: a stream of a reader closed since the open is closed, and
        # ``IOBase.__enter__`` would raise its closed-file error first.
        try:
            # The stream is this call's: a close() that overtakes it raises the
            # reader's closed error naming read(), not the closed-file ValueError,
            # also once the shutdown has closed the stream (below).
            f._checkpoint = partial(self._state.check_open, "read()")
            if max_bytes is not None:
                return self._read_capped(f, member, max_bytes)
            # One completing read, not bounded chunks: a codec may decide where the
            # member ends only on the read that completes it (the zlib accelerator
            # hands a second concatenated stream to the standard library there, and a
            # bounded read past the first stream's end could not take its bytes back).
            # A close() on another thread defers until this read is out (the read is
            # a counted stream call), and its next checkpoint raises the closed error.
            data = f.read()
            self._state.check_open("read()")
            if self._config.recover_partial_data is PartialDataRecovery.ALL:
                # At ALL the read to the end returns a damaged member's bytes and
                # keeps the error for the next read: make it, so this call raises at
                # every level, as its contract says.
                f.read()
            return data
        except ValueError as exc:
            # Only the stream's own closed-file error (marked): a caller's
            # ValueError, from a callback that also closed the reader, escapes as is.
            if is_closed_reader_error(exc):
                self._state.check_open("read()")
            raise
        finally:
            f.close()

    def _read_capped(
        self, f: ArchiveStreamImpl, member: str | ArchiveMember, max_bytes: int
    ) -> bytes:
        """The rest of ``f``, or :class:`ResourceLimitError` when it is over ``max_bytes``.

        Reads bounded chunks to the end of the stream, whatever size is recorded: a
        recorded size may be wrong, and asking for one byte past the cap is what tells a
        member of exactly ``max_bytes`` from a larger one. The zlib accelerator, which
        settles where the member ends only on a completing read, accepts what bounded
        reads took past it, as it does for a caller of ``open()``. The read that finds
        the end also raises an error kept under ``PartialDataRecovery.ALL``.
        """
        name = member if isinstance(member, str) else member.name
        size = f.size
        if size is not None and size > max_bytes:
            raise self._over_cap(name, max_bytes, f"it holds {size} bytes")
        # ``getvalue`` hands over the buffer without a copy, so the peak stays near the
        # cap; joining a list of chunks would hold the data twice.
        data = io.BytesIO()
        total = 0
        while chunk := f.read(min(max_bytes + 1 - total, _CAPPED_READ_CHUNK)):
            total += len(chunk)
            if total > max_bytes:
                raise self._over_cap(name, max_bytes, "its data goes on past that")
            data.write(chunk)
        self._state.check_open("read()")
        return data.getvalue()

    def _over_cap(self, name: str, max_bytes: int, why: str) -> ResourceLimitError:
        return ResourceLimitError(
            f"Member is over max_bytes={max_bytes} of this read() call: {why}. Pass a "
            f"larger max_bytes, or read it in pieces with open().",
            source_format=self._format,
            archive_name=self._archive_name,
            member_name=name,
        )

    # --- Public API: verify_all() and checks that span members ------------------------

    @override
    def verify_all(self) -> VerifyReport:
        # The report covers the listing's emits and the ones this call makes on its own
        # thread. One pass from admission to the report: neither open() nor another pass
        # can start between the stream pass, the spanning passes and the report. The
        # nested stream pass and report are filed under it by name (``parent``), not
        # through an internal-open window, so a callback that runs meanwhile (a
        # password provider, ``on_diagnostic``) is still refused as re-entry.
        self._state.require_open("verify_all()")
        token = self._acquire_pass("verify_all", PassKind.DATA)
        try:
            # What the listing emitted before the call: the report holds it as it
            # holds the listing's ``structure_error``, whether or not the listing ran
            # first. What it emits from here on is in the call's own scope.
            listed_before = self._listing_scope.summary()
            with self._diagnostics_collector.scoped() as scope:
                failures = self._verify_all_failures(token)
                self._members_report(parent=token)
        finally:
            self._state.release_pass(token)
        return VerifyReport(
            failures=failures,
            structure_error=self._listing_error(),
            diagnostics=joined_summaries(listed_before, scope.summary()),
        )

    def _verify_all_failures(
        self, parent: OperationToken
    ) -> tuple[tuple[ArchiveMember, ArchiveyError], ...]:
        """Read every member that has something left to prove; the ones that failed."""
        if not self._streaming:
            self._run_outer_codec_check(parent)
        failures: list[tuple[ArchiveMember, ArchiveyError]] = []
        spanning: list[SpanningCheckError] = []
        retry_next: set[int] = set()
        self._unraised_spanning.clear()

        # A member at its ceiling has nothing left to prove; one whose ceiling is NONE
        # (a key nothing can prove) is read again, so its length checks run each time.
        # So is one the last call found in a failed spanning check, at its ceiling or
        # not: the check is read again, to fail it again or (a password supplied
        # since) to pass. So is each member of a spanning check that has not passed
        # yet (``_awaiting_spanning_checks``): a read that skipped the check (a
        # seekable read of a 7z folder member) can leave every member it covers at
        # its ceiling, and only a read of them all in order runs it.
        retry = self._spanning_retry | self._awaiting_spanning_checks()

        def selector(m: ArchiveMember) -> bool:
            ceiling = m.verifiable
            return (
                ceiling is Verification.NONE or m.verified < ceiling or id(m) in retry
            )

        passing = self._stream_members(
            selector, FileCopyPass(streams=True), hold_to_ratio=True, parent=parent
        )
        with MemberPassImpl(passing) as members:
            it = iter(members)
            while True:
                try:
                    m, stream = next(it)
                except StopIteration:
                    break
                except DiagnosticRaisedError:
                    raise
                except StreamChecksumError as e:
                    # A codec checksum over the archive stream failed (a .tar.gz
                    # trailer). It may cover only some of the files (a concatenated
                    # .tar.gz, a multi-frame .tar.zst), and nothing says which, so
                    # every listed file is a failure, read in this pass or not: a
                    # false failure beats a false pass (DR-1). members_report().error
                    # holds it too.
                    # In listing order; a member that already failed keeps its error.
                    earlier = {id(m): (m, err) for m, err in failures}
                    failures = [
                        earlier.pop(id(m), (m, e))
                        for m in self._listed
                        if m.is_file or id(m) in earlier
                    ]
                    failures.extend(earlier.values())
                    break
                except CorruptionError as e:
                    if from_source_callback(e):
                        # The caller's own stop (a diagnostic's delivery raised it),
                        # not damage that stops the listing.
                        raise
                    # Damage that stops the listing: members_report().error holds it.
                    break
                if stream is None:
                    # No data to read: what it has now is all it can reach.
                    raise_member_level(m, m.verified, m.verified)
                    continue
                try:
                    if id(m) in retry:
                        # verify() reads nothing for a member at its ceiling; the
                        # spanning check needs its bytes and its end read again.
                        while stream.read(_VERIFY_ALL_CHUNK):
                            pass
                    else:
                        stream.verify()
                except DiagnosticRaisedError:
                    raise
                except ArchiveyError as e:
                    if from_source_callback(e):
                        raise
                    failures.append((m, e))
                    if isinstance(e, SpanningCheckError):
                        spanning.append(e)
                        retry_next.add(id(m))
                        retry_next.update(id(c) for c in e.covers)
        # The checks the reader runs itself over bytes no member read reaches: they
        # pass or fail into ``_spanning_unreachable``, taken below.
        self._state.check_open("verify_all()")
        self._run_spanning_passes(frozenset(id(m) for m, _ in failures))
        for error in self._unraised_spanning.values():
            spanning.append(error)
            retry_next.update(id(c) for c in error.covers)
        self._unraised_spanning.clear()
        unproven = self._unproven_checksum_ids()
        for error in self._spanning_unreachable.values():
            # Only the members still short of what the check would prove: one that
            # reached CHECKSUM another way since has nothing left to fail, unless only
            # checks the spanning one would confirm raised it
            # (``_unproven_checksum_ids``).
            pending = tuple(
                c
                for c in error.covers
                if c.verified is not Verification.CHECKSUM or id(c) in unproven
            )
            if pending:
                spanning.append(SpanningCheckError(error.raw_message, covers=pending))
                spanning[-1].__cause__ = error.__cause__
                spanning[-1].archive_name = error.archive_name
        self._spanning_retry = retry_next
        if spanning:
            failures = self._with_spanning_failures(failures, spanning)
        return tuple(failures)

    def _run_spanning_passes(self, failed: frozenset[int]) -> None:
        """Run the backend's own checks over several members that no member read
        reaches (a DMG partition's CRC-32s), after ``verify_all()`` read the members;
        ``failed`` holds the ids of the members whose read failed. Each check passes
        (``_spanning_check_ran``) or keeps its failure for every later call
        (``_spanning_unreachable``). The default has none."""

    def _outer_codec(self) -> BinaryIO | None:
        """The codec stream the whole archive is read from (a ``.tar.gz``'s), or
        ``None``. A backend that returns one calls
        :meth:`_raise_members_the_codec_checked` at the end of its walk and overrides
        :meth:`_codec_covers`."""
        return None

    def _codec_covers(self, member: ArchiveMember) -> bool:
        """Whether ``member`` is a file whose data is a slice of the outer codec's
        decoded bytes, which that codec's whole-stream checksum covers."""
        raise NotImplementedError

    def _raise_members_the_codec_checked(self) -> None:
        """Raise every listed file to ``CHECKSUM`` when the outer codec's checksum
        covered it.

        Runs when a walk has ended, at the codec's end, where its whole-stream checksum
        (a gzip trailer, a bzip2 stream CRC) is checked. When the codec stream proves it
        matched over a decode from its start with no gap, every member's bytes passed
        it, read or not (``verification-level-redesign``, the spanning checks). A walk
        cut short raises nothing. When the walk ended without that proof because a frame
        has no check, the members marked as covered fall to what their own reads reach
        (``drop_spanning_ceiling``). When the check exists and did not cover this
        decode, the archive ends early or a pass went back for a member behind the walk
        (:meth:`_open_member_in_walk`). Both are treated as damage: the members keep the
        ceiling and are failures of every later ``verify_all()``
        (``_note_spanning_unreachable``), which first decodes the stream once more to
        tell the two apart (:meth:`_run_outer_codec_check`).
        """
        codec = self._outer_codec()
        if codec is None:
            return
        self._codec_unchecked_to = None
        proofs = ask_verification_proofs(codec)
        if not (proofs.ended and proofs.content):
            if proofs.frame_unchecked or not proofs.content_possible:
                # A frame with no check: no read of this archive can check every
                # byte. That is the format, not damage.
                for member in self._listed:
                    drop_spanning_ceiling(member, Verification.LENGTH)
            else:
                self._codec_unchecked_to = codec.tell()
                self._note_spanning_unreachable("codec", self._listed, None)
            return
        self._spanning_check_ran("codec")
        for member in self._listed:
            if self._codec_covers(member):
                raise_member_level(member, Verification.CHECKSUM, Verification.CHECKSUM)

    def _run_outer_codec_check(self, parent: OperationToken) -> None:
        """Let the outer codec's checksum run before ``verify_all()`` reads a member.

        It counts only over one decode from start to end. A pass that starts while the
        walk is part-way (the caller left an earlier pass) goes back for the members
        behind the walk, which breaks that decode. So:

        - A walk that is part-way is finished first, forward from where it stands.
        - A walk that ended after such a pass has the codec decode its stream again, as
          far as the walk read it.

        Either way the members the checksum then proves have nothing left to read, so
        this replaces the decode their reads would take. A decode that fails, or that
        ends without the check, leaves the members as failures.
        """
        codec = self._outer_codec()
        if codec is None or not ask_verification_proofs(codec).content_possible:
            return
        if self._listed and not self._walk_done:
            self._members_report(parent=parent)
        left = self._codec_unchecked_to
        if left is None:
            return
        try:
            with self._translated_errors():
                codec.seek(0)
                while left:
                    self._state.check_open("verify_all()")
                    chunk = codec.read(min(left, _VERIFY_ALL_CHUNK))
                    if not chunk:
                        return
                    left -= len(chunk)
                # The codec's end checks run on the read that finds nothing more.
                codec.read(1)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            self._note_spanning_unreachable("codec", self._listed, exc)
            return
        self._raise_members_the_codec_checked()

    def _awaiting_spanning_checks(self) -> set[int]:
        """The ids of the members of each check that spans members and has not passed.

        ``verify_all()`` reads each of them again, at its ceiling or not, as it reads
        the members of a failed one (``_spanning_retry``). A backend with such checks
        overrides this; the default has none.
        """
        return set()

    def _unproven_checksum_ids(self) -> set[int]:
        """The ids of the members at ``CHECKSUM`` that a check over several members
        has still to confirm.

        A compressed TAR raises a file from the codec's block checks before the
        stream's whole check runs (``TarReader._refresh_member_levels``). Each block
        passed its CRC, but only the whole check shows that no block is missing or out
        of order. When damage keeps that check from running, such a file is a failure
        of ``verify_all()`` like the ones below their ceiling
        (``_note_spanning_unreachable``). The default has none.
        """
        return set()

    def _note_unraised_spanning(self, key: object, error: SpanningCheckError) -> None:
        """Keep a failed spanning check that no read raises, for ``verify_all()``.

        A backend calls this when the read that reached the check raised the reading
        member's own, more precise error instead. ``key`` names the check (a 7z
        folder index): a later failure of the same check replaces the earlier one, so
        what is held stays bounded by the number of checks, however often it is read.
        """
        self._unraised_spanning[key] = error

    def _note_spanning_unreachable(
        self,
        key: object,
        members: Iterable[ArchiveMember],
        cause: BaseException | None,
    ) -> None:
        """Keep, for every later ``verify_all()``, the members a check over several of
        them covers when that check did not run.

        ``verifiable`` is what a read could reach if nothing were damaged, so damage
        does not lower it. The members the check alone would have proved
        (``ArchiveMember._spanning_checksum``) and that have not reached ``CHECKSUM``
        another way (or reached it only through checks this one would confirm,
        ``_unproven_checksum_ids``) are returned as failures instead, so ``verify_all()`` leaves no
        member below its ceiling unexplained. ``cause`` is the error that stopped the
        read, or ``None`` when the read ended without reaching the check, which
        damage is the likely reason for. ``key`` names the check; a later note for
        the same check replaces this one.
        """
        unproven = self._unproven_checksum_ids()
        covers = tuple(
            m
            for m in members
            if m._spanning_checksum
            and (m.verified is not Verification.CHECKSUM or id(m) in unproven)
        )
        if not covers:
            return
        names = ", ".join(quoted(member.name) for member in covers[:5])
        if len(covers) > 5:
            names += f" and {len(covers) - 5} more"
        why = (
            "the read did not reach that check, most likely because the archive "
            "ends early"
            if cause is None
            else exception_detail(cause)
        )
        error = SpanningCheckError(
            f"A check over several members did not run, so nothing confirms the data "
            f"of {names}: {why}",
            covers=covers,
        )
        # Kept for later calls, so without the frames of this one.
        error.__cause__ = None if cause is None else without_frames(cause)
        error.archive_name = self._archive_name
        self._spanning_unreachable[key] = error

    def _spanning_check_ran(self, key: object) -> None:
        """The check ``key`` names has run to its end: whatever damage kept it from
        running before (``_note_spanning_unreachable``) no longer applies."""
        self._spanning_unreachable.pop(key, None)

    def _with_spanning_failures(
        self,
        failures: list[tuple[ArchiveMember, ArchiveyError]],
        spanning: list[SpanningCheckError],
    ) -> list[tuple[ArchiveMember, ArchiveyError]]:
        """``failures`` plus every member a failed spanning check covers, in listing
        order. A member that failed on its own keeps its own error. A member whose
        read only carried the error of a check that does not cover it, and whose own
        check passed (it is at its ceiling), is not a failure."""
        found = {
            id(m): (m, e)
            for m, e in failures
            if not (
                isinstance(e, SpanningCheckError)
                and all(c is not m for c in e.covers)
                and m.verified >= m.verifiable
            )
        }
        for error in spanning:
            for member in error.covers:
                found.setdefault(id(member), (member, error))
        order = {id(m): i for i, m in enumerate(self._listed)}
        return sorted(found.values(), key=lambda pair: order.get(id(pair[0]), -1))

    # --- Public API: stream_members() -------------------------------------------------

    @override
    def stream_members(
        self,
        members: MemberSelectorArg = None,
        *,
        file_copy_streams: bool = True,
    ) -> MemberPass[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        """Yield (member, stream) pairs. members is a selector filter (no transform).

        The stream is ``None`` for every member :func:`pass_has_data` rejects (see
        there for the one shape where that differs from ``open()``). The yielded
        stream is owned by the iterator: advancing closes/invalidates the
        previous stream before the next pair is produced. It never seeks, on any
        format and whatever ``seekable_members`` says (``_iter_stream_members`` makes
        each handle forward-only); ``tell()`` works.
        """
        check_bool(file_copy_streams, call="stream_members(file_copy_streams=…)")
        return MemberPassImpl(
            self._stream_members(
                members, FileCopyPass(streams=file_copy_streams), hold_to_ratio=True
            )
        )

    def _stream_members(
        self,
        members: MemberSelectorArg,
        copies: FileCopyPass,
        *,
        hold_to_ratio: bool = False,
        parent: OperationToken | None = None,
    ) -> Generator[tuple[ArchiveMember, ArchiveStreamImpl | None], None, None]:
        """``stream_members()`` with the file-copy handling given whole.

        ``parent`` files the pass under a pass the caller already holds
        (``verify_all()``), instead of taking a pass of its own.

        The extraction coordinator calls this directly, to pass ``keep_source``, and
        leaves ``hold_to_ratio`` off: its own tracker holds what it writes to the limits
        of the ``extract_all`` call (``_hold_to_ratio``).
        """
        self._state.require_open("stream_members()")
        # Validate here rather than inside the generator: a generator body does not
        # run until the first next(), so a check left there raised at a call site
        # that did not make the mistake.
        selector = normalize_member_selector(members)
        # Report unmatched entries only for a selector built here from the caller's
        # collection. A CollectionSelector passed in is an internal caller's (the
        # extraction coordinator), and that caller reports for itself.
        report = (
            selector
            if isinstance(selector, CollectionSelector) and selector is not members
            else None
        )
        if isinstance(selector, CollectionSelector):
            # A name or identity set can be asked ahead, recording nothing, so a solid
            # RAR pass keeps no source whose copies this pass will not yield.
            collection = selector
            copies = replace(
                copies, wanted=lambda m: collection.would_select(m, (m.name,))
            )
        return self._iter_stream_members(
            selector, report, copies, hold_to_ratio=hold_to_ratio, parent=parent
        )

    def _iter_stream_members(
        self,
        selector: Callable[[ArchiveMember], bool] | None,
        report: CollectionSelector | None = None,
        copies: FileCopyPass = DEFAULT_FILE_COPY_PASS,
        *,
        hold_to_ratio: bool = False,
        parent: OperationToken | None = None,
    ) -> Generator[tuple[ArchiveMember, ArchiveStreamImpl | None], None, None]:
        """The ``stream_members()`` pass around the backend's :meth:`_iter_with_data`.

        What it adds, the same for every backend: the pass token, refused beside a
        stream from ``open()``, the report pinned before the first member, a file
        copy's stream closed unopened (the member
        comes through with ``None``) unless ``copies.streams``, the ``selector``,
        forward-only member streams, the ratio hold when ``hold_to_ratio``, and closing
        each stream when the pass moves on. When the pass reaches the end, ``report``
        records the selector's entries no member matched. A ``close()`` that finds the
        pass suspended at a yield winds it down (``wind_down``).
        """
        # A data pass: refused beside another call, and beside a stream from open(), at
        # its first next(). Its streams are not registered for close() to find: the
        # pass winds them down.
        token = (
            self._acquire_pass("stream_members", PassKind.DATA)
            if parent is None
            else self._state.acquire_child(parent, "stream_members")
        )
        call_name = f"{(parent or token).name}()"
        # Each read is a checkpoint: a close() stops the pass's reads within one
        # chunk, with the error naming the public call. One for every stream.
        checkpoint = partial(self._state.check_open, call_name)
        state = self._state
        current: ArchiveStreamImpl | None = None
        source_closer: Callable[[], None] | None = None
        pinned = False

        def cleanup() -> None:
            # The backend's pass, whose finally frees what the pass holds (a solid
            # block, an unrar pipe).
            if source_closer is not None:
                source_closer()

        def wind_down() -> None:
            # The pass's pass_closer, run by close() while the pass is suspended at a
            # yield, and by the pass's own finally: close the stream the caller may
            # still hold (``current``; nothing else will, as it is not registered),
            # then the backend's pass. The pass's cleanup runs once that stream is out
            # of every call: now, or on the way out of a call of it on another thread
            # (``ArchiveStreamImpl._close_or_hand_off``).
            nonlocal current
            stream, current = current, None
            if stream is None or stream._calls is None:
                try:
                    if stream is not None:
                        stream._close_owned()
                finally:
                    cleanup()
                return
            stream._close_or_hand_off(then=cleanup)

        try:
            if self._streaming:
                self._enter_forward_pass("stream_members()")
            if (
                parent is None
                and selector is not None
                and not isinstance(selector, CollectionSelector)
            ):
                asked = self._ask_ahead(selector)
                if asked is not None:
                    checkpoint()  # The predicate may have closed the reader.
                    selector, copies = asked, replace(copies, wanted=asked)
            source = self._iter_with_data(copies)
            source_closer = _closer_of(source)
            self._state.set_pass_closer(token, wind_down)
            for m, stream in source:
                if not pinned:
                    # The pass's startup (an upfront drain, the random-access list
                    # build) has run by its first member.
                    self._pin_pass(token)
                    pinned = True
                if (
                    not copies.streams
                    and stream is not None
                    and m.extra.get(EXTRA_IS_FILE_COPY)
                ):
                    # Never opened, so closing it reads and decodes nothing.
                    stream.close()
                    stream = None
                if selector is None or selector(m):
                    if stream is not None and self._reports_member_read(m):
                        stream = self._reporting_stream(m, stream)
                    if type(stream) is SmallMemberStream:
                        # It does the same for itself when it becomes ordinary.
                        stream._checkpoint = checkpoint
                        stream._hold_to_ratio = hold_to_ratio
                        if hold_to_ratio:
                            self._hold_to_ratio(None, m, counted_as=m)
                    elif stream is not None:
                        # One rule for every backend, here rather than in each
                        # _iter_with_data: a pass handle never seeks. A seek would
                        # re-decode behind the pass, and a handle that could seek on
                        # some formats only is a per-format accident callers would
                        # come to rely on. seekable_members=True is for open().
                        stream._make_forward_only()
                        stream._checkpoint = checkpoint
                        stream._bind_reader(state)
                        stream._level.member = m
                        stream._level.refresh = self._level_refresh_fn
                        if hold_to_ratio:
                            self._hold_to_ratio(stream, _data_owner(m), counted_as=m)
                    current = stream
                    # Suspended at the yield: this thread runs the caller's loop body,
                    # which is not re-entry (see OperationToken.suspended).
                    self._state.set_suspended(token, True)
                    try:
                        yield m, stream
                    except BaseException:
                        # Not a finally calling resume(): on a reader closed meanwhile
                        # it raises, which would replace the caller's own exception.
                        # The success path unsuspends inside resume().
                        self._state.set_suspended(token, False)
                        raise
                    # close() may have closed the reader while the pass was suspended.
                    self._state.resume(token, "stream_members()")
                    if current is not None:
                        # Before the walk moves (stepping ``source`` reads the next
                        # header, or drains this member's data): the pass closes
                        # the stream it handed out, or refuses to move on while
                        # another thread is in a call of it. No callback check:
                        # ``resume()`` refused a callback inside a read of it.
                        current._move_on()
                        current = None
                elif stream is not None:
                    stream.close()
            # Only a pass that reached the end has offered every member. A caller
            # that stops early never gets here (the generator is closed at a yield).
            # The last stream closed as the pass moved past it, so a diagnostic its
            # close emits comes before the unmatched ones.
            if report is not None:
                report.report_unmatched(self._diagnostics_collector, self._archive_name)
        finally:
            # The stream the caller may still hold and the backend's pass are closed
            # here, not left to be dropped: what the pass holds (an unrar process for a
            # solid RAR) then ends now, and not only when an interpreter without
            # reference counting (PyPy) collects it. When close() found the pass
            # suspended at a yield, it took the wind-down: its stream-shutdown step
            # closes both at once, or, while a read of that stream runs on another
            # thread, hands the close and the pass cleanup to that read's way out
            # (``_close_or_hand_off(then=cleanup)``), so nothing closes under it.
            try:
                if self._state.keep_own_closer(token):
                    wind_down()
            finally:
                self._state.release_pass(token)
            # A close() interrupted inside its stream-shutdown step handed the step
            # back with the pass wind-down lease still held. Finish it here, so
            # dropping this iterator still reaches teardown without another close().
            # A no-op when close() finished the step, or the reader is still open.
            # A failure here propagates out of the generator's close(), or, when the
            # generator is being collected, goes to sys.unraisablehook.
            if not self._state.lifecycle_is_open():
                self._maybe_teardown(self._finish_stream_shutdown_step())

    # --- Public API: extract_all() ----------------------------------------------------

    def _check_extraction_dest(self, dest: Path) -> None:
        """Refuse a destination this reader's own source would read back.

        No-op here; ``DirectoryReader`` refuses a destination inside its root.
        Called before anything is created.
        """

    @override
    def extract_all(
        self,
        dest: str | Path,
        *,
        members: MemberSelectorArg = None,
        filter: MemberFilter | None = None,
        policy: ExtractionPolicy | ExtractionPolicyStr = ExtractionPolicy.STRICT,
        overwrite: OverwritePolicy | OverwritePolicyStr = OverwritePolicy.ERROR,
        on_problem: OnProblem | OnProblemStr | None = None,
        on_progress: Callable[[ExtractionProgress], None] | None = None,
        limits: ExtractionLimits | None = None,
        dry_run: bool = False,
    ) -> ExtractionReport:
        """Extract members to dest via the shared ``ExtractionCoordinator``."""
        # At the boundary, not on use: the coordinator tests these with ``is``, so an
        # unrecognised value is not refused there, it silently takes the other branch.
        policy = coerce_enum(
            policy, ExtractionPolicy, call="extract_all()", param="policy="
        )
        overwrite = coerce_enum(
            overwrite, OverwritePolicy, call="extract_all()", param="overwrite="
        )
        on_problem = coerce_enum(
            OnProblem.FINISH if on_problem is None else on_problem,
            OnProblem,
            call="extract_all()",
            param="on_problem=",
        )
        check_bool(dry_run, call="extract_all(dry_run=…)")
        self._state.require_open("extract_all()")
        check_extraction_limits(limits, call="extract_all(limits=…)")
        check_callable(on_progress, call="extract_all(on_progress=…)")
        # ``filter`` is not consulted until the first member is offered, by which point
        # the extraction is under way; a non-callable there reads as
        # ``TypeError: 'int' object is not callable`` with nothing naming the argument.
        check_callable(filter, call="extract_all(filter=…)")
        # ``members=`` is checked before dest is created, for the same reason as
        # filter: a refusal that has already touched the disk is a side effect of a
        # call the caller got wrong. It is normalized here once and only the result is
        # passed on, because ``members`` may be a one-shot iterable that a second read
        # would find empty.
        selector = normalize_member_selector(members)
        dest_path = check_dest(dest, call="extract_all(dest=…)")
        check_path_not_empty(dest_path, call="extract_all()")
        self._check_extraction_dest(Path(dest_path))
        # Check (but do not enter) the single-pass guard here, so a second extract_all
        # on a streaming reader fails with this method's name; the coordinator drives
        # the pass through the public stream_members(), which enters it properly.
        if self._streaming:
            self._guard_forward_pass_entry("extract_all()")
        # Imported here (not at module top) to keep the import graph tidy: extraction.py
        # type-checks against BaseArchiveReader.
        from archivey.internal.extraction import ExtractionCoordinator

        # The reader's open config applies to the whole reader lifetime; only the
        # extraction limits have a per-call override (`dev-docs/topics/limits.md`).
        effective_limits = (
            limits if limits is not None else self._config.extraction_limits
        )
        collector = self._diagnostics_collector
        coordinator = ExtractionCoordinator(
            policy=policy,
            overwrite=overwrite,
            on_problem=on_problem,
            on_progress=on_progress,
            selector=selector,
            filter=filter,
            limits=effective_limits,
            ratio=self._ratio_limits(),
            dry_run=dry_run,
        )
        # A data pass, taken before anything reads the archive or touches dest: a
        # refusal reads no index, runs no callback and creates nothing.
        token = self._acquire_pass("extract_all", PassKind.DATA)
        try:
            # The coordinator's passes are filed under this one by name, with no
            # internal-open window, so a callback it runs (a filter, on_progress, a
            # password provider) cannot call the reader: it is refused as re-entry.
            # The report covers only the emits this call makes, on its own thread:
            # open-phase diagnostics stay on reader.diagnostics, and on a CONCURRENT
            # reader other threads emit into the same collector meanwhile.
            coordinator.pass_token = token
            coordinator.checkpoint = partial(self._state.check_open, "extract_all()")
            with collector.scoped() as scope:
                results = coordinator.run(self, dest_path)
        finally:
            self._state.release_pass(token)
        report = ExtractionReport(
            results=tuple(results),
            diagnostics=scope.summary(),
            _dry_run_top_level=coordinator.dry_run_top_level,
            _dry_run_links=coordinator.dry_run_links,
            _dry_run_entries=coordinator.dry_run_entries,
            _resource_usage=self._resource_usage(),
        )
        if on_problem is OnProblem.FINISH:
            _raise_first_problem(report, self._archive_name)
        return report

    # --- Public API: close() and the context manager ----------------------------------

    @override
    def close(self) -> None:
        """Close the reader.

        Marks the reader closed and returns, in both modes. It never waits for a call
        running on another thread and never refuses, and a callback of the reader's
        own call may call it to cancel that call. From here on every call on the
        reader raises ``ArchiveyUsageError``; a call already running stops at its next
        checkpoint (the end of a ``read()``, a chunk of a pass's member read, a batch of a
        listing, the next member of a pass, the return of an ``extract_all()``
        progress callback, before a member is moved into place) with the same error.
        Still-open member streams are closed, as ``tarfile.TarFile.close()`` closes
        its own: a stream's next call raises ``ValueError``.
        A ``stream_members()`` pass suspended at a yield is wound down; one that is
        running winds itself down.

        Nothing physical happens beside a running call, member-stream calls (a
        ``read()`` on another thread) included: the streams' inner closes, the pass
        wind-down and the archive's teardown run here when no call is running, else
        once, in that order, when the last call returns. Idempotent, also when two
        threads call it at once.
        """
        if self._closed:
            return
        # Every step below is idempotent on its own (a spent claim refuses), so
        # ``_closed`` is set only at the end, and only once the stream-shutdown step is
        # spent: an interrupt in between, or a peer close() that found the step's
        # holder still working, leaves teardown reachable instead of short-circuited by
        # the check above. The next close() reaches it, and so does the suspended
        # pass's own finally (see _finish_stream_shutdown_step()).
        self._state.mark_reader_closed()
        self._close_nested_readers()
        pending = self._finish_stream_shutdown_step()
        # Unconditional: claim_teardown() refuses while a lease or a running call
        # remains, or once claimed. A running call's own release runs it then
        # (_teardown_after_call). With teardown already claimed, it still raises
        # ``pending``.
        self._maybe_teardown(pending)
        if self._state.stream_shutdown_done():
            self._closed = True

    def _close_nested_readers(self) -> None:
        """Close every reader ``open_nested`` returned that is still open, and so its
        member stream and kept bytes; a later call on one raises the closed error. An
        inner reader's own teardown failure is dropped, as ``close_source`` drops the
        source's: this close goes on. An interrupt propagates and leaves the inner
        reader recorded (it leaves only when its teardown completes), so the next
        ``close()`` finishes it."""
        with self._nested_lock:
            children = list(self._nested_readers)
        for child in children:
            with contextlib.suppress(Exception):
                child.close()

    def _forget_nested_reader(self, reader: BaseArchiveReader) -> None:
        """Drop an inner reader whose teardown completed; run by its teardown."""
        with self._nested_lock:
            self._nested_readers.discard(reader)

    def _finish_stream_shutdown_step(self) -> BaseException | None:
        """Wind a suspended pass down and close member streams, if this call may.

        Returns a held failure (an ``Exception`` or a caller's ``CallerStop``) from either,
        for ``_maybe_teardown()`` to raise.
        Called by ``close()`` and, once the reader is closed, by the ``finally`` of a
        ``stream_members()`` pass: the pass wind-down lease has no other releaser, so
        a pass dropped after an interrupted ``close()`` must still be able to finish
        the step itself.
        """
        # Exactly one caller winds the pass down and closes the streams.
        # mark_reader_closed() returns False both when this thread transitioned with
        # leases outstanding and when a peer had already closed, so it cannot tell the
        # owner from a late caller -- and ArchiveStream.close tests `self.closed` outside
        # its lock, so two concurrent close() calls could otherwise both reach
        # inner.close() on the same stream.
        pending: BaseException | None = None
        # This call's claim on the step. The claim is the single store of this ticket in
        # the state, and it is taken inside the try below, so an interrupt anywhere
        # after it reaches the except arm, which hands the claim back. Whoever calls
        # this next -- a later close(), or the pass's own finally -- then retakes it and
        # drops the pass wind-down lease, which only the holder of the claim may drop:
        # a peer sees the claim held and must not drop a lease while the holder's
        # closer runs.
        ticket = object()
        try:
            if self._state.claim_stream_shutdown(ticket):
                # A stream_members() pass suspended at a yield: its wind-down closes
                # the stream the caller holds (not registered, so the stream close
                # below does not reach it), then the backend's pass iterator, whose
                # finally frees the pass's own resources. The transition took a lease with the
                # closer, so no stream close in here can claim teardown; it runs at
                # the caller's _maybe_teardown(), after finish_stream_shutdown() drops
                # the lease. An Exception from the wind-down or the stream shutdown is
                # held and returned for _maybe_teardown() to raise after teardown.
                try:
                    closer = self._state.take_pass_wind_down()
                    if closer is not None:
                        closer()
                # A caller's stop too: the shutdown and teardown still run.
                except (Exception, CallerStop) as exc:  # noqa: BLE001 - raised by _maybe_teardown
                    pending = exc
                finally:
                    try:
                        self._close_public_streams()
                    except (Exception, CallerStop) as exc:  # noqa: BLE001 - raised by _maybe_teardown
                        pending = combined(
                            pending,
                            exc,
                            "winding down the pass and closing member streams both "
                            "failed",
                        )
                self._state.finish_stream_shutdown(ticket)
        except BaseException:
            # An interrupt: hand the claim back unless it was spent, then propagate.
            self._state.abandon_stream_shutdown(ticket)
            raise
        return pending

    def _close_public_streams(self) -> None:
        """Close member streams that are still open, in the order they were opened.

        Each close releases that stream's lease, and the last one triggers teardown
        through the ordinary path -- so the source is always closed *after* the streams
        reading through it, never underneath one.
        """
        failures: list[BaseException] = []
        # A snapshot: each close removes its stream from the registry (the lease hook).
        for stream in self._state.live_streams():
            if stream._inner_closed():
                continue
            try:
                # As the owner: unlike the stream's own close(), no callback check
                # (``refuse_callback_close``).
                stream._close_owned()
            except BaseException as exc:  # noqa: BLE001 - report every failure, not the first
                failures.append(exc)
        raise_collected(failures, "closing member streams during reader close failed")

    @override
    def __enter__(self) -> Self:
        self._state.require_open("__enter__")
        return self

    @override
    def __exit__(self, *args: object) -> None:
        self.close()

    # --- Open-time validation and error stamping --------------------------------------

    def _adopt_listing_scope(self, opening: DiagnosticScope) -> None:
        """Count the listing's emits from here on in ``opening``, the scope
        ``open_archive`` entered while it built this reader.

        It already holds every emit the reader's own scope holds, open-time walk
        steps included, and the emits of an open that reads its index outside a walk
        step (ZIP's central directory) as well.
        """
        self._listing_scope = opening

    def _validate_at_open(self) -> None:
        """Check the source decodes, once ``open_archive`` has set format provenance.

        A no-op by default. A backend that validates at open does it here rather than in
        ``__init__``, so a failure is stamped by :meth:`_stamp_error_context` with the
        provenance ``open_archive`` sets after construction (``format_unconfirmed`` and
        its diagnostic). ``open_archive`` closes the reader if this raises.
        """

    def _stamp_error_context(
        self, exc: ArchiveyError, member_name: str | None = None
    ) -> None:
        """Stamp format/archive/member context onto an ArchiveyError if not already set,
        and mark a decode failure under an unconfirmed format (see
        :func:`~archivey.internal.format_provenance.stamp_error_context`)."""
        stamp_error_context(
            exc,
            archive_format=self._format,
            archive_name=self._archive_name,
            provenance=self._format_provenance,
            collector=self._diagnostics_collector,
            member_name=member_name,
            claim_diagnostic=self._claim_unconfirmed_diagnostic,
        )

    def _claim_unconfirmed_diagnostic(self) -> bool:
        """Whether this reader has yet to emit its unconfirmed-format diagnostic, which
        is one provenance fact per reader. Claimed before the emit, under a lock, so two
        threads failing at once on a CONCURRENT reader do not both emit."""
        with self._unconfirmed_failure_lock:
            if self._unconfirmed_failure_emitted:
                return False
            self._unconfirmed_failure_emitted = True
            return True


class _ProgressivePassIterator(Iterator[ArchiveMember]):
    """Instance-held streaming pass: a cursor over the reader's one member walk.

    A generator would be closed (and its post-loop tail skipped) when a consumer
    breaks out of ``for member in reader``; this iterator survives early exit so
    :meth:`BaseArchiveReader.members_report` can drain the remainder.

    The cursor reads ``_listed`` and pulls from the walk only when it reaches the end
    of what has been walked, so a peek that drained the walk ahead of it hands the pass
    the same objects. It finalizes when *it* steps past the last member of an ended
    walk, not when the walk ends: a pass abandoned after a peek drained the walk
    resolves no links and publishes nothing.
    """

    def __init__(self, reader: BaseArchiveReader) -> None:
        self._reader = reader
        self._pos = 0
        self._finished = False
        self._error: BaseException | None = None

    @override
    def __iter__(self) -> _ProgressivePassIterator:
        return self

    @override
    def __next__(self) -> ArchiveMember:
        stop = self._reader._walk_stop
        if self._error is not None and stop is not None:
            # A caller's stop ended the pass: it holds, as for every later pull.
            stop.raise_again()
        if self._error is not None:
            # The pass previously failed. A plain retry could step past the end of a
            # PARTIAL listing and finalize it as the complete, resolved member cache —
            # members_report() would then silently return a truncated listing after the
            # caller caught the original error. Fail loud and keep the cache unpublished.
            failure = as_raised_to_caller(self._error)
            err = ReadError(
                "The archive scan previously failed "
                f"({type(failure).__name__}); the member list is incomplete and "
                "cannot be resumed. Reopen the archive to retry."
            )
            raise err from failure
        if self._finished:
            raise StopIteration
        reader = self._reader
        with reader._walk_lock:
            try:
                member = self._step_locked()
            except BaseException as exc:
                # A failed pull poisons the walk as well (``_abandon_walk``); this keeps
                # the pass's own answer the same whichever a retry reaches first.
                self._error = exc
                raise
        if member is None:
            # The cursor stepped past the last member of an ended walk.
            self._finished = True
            try:
                reader._finalize_pass_links(error=reader._walk_error)
            except BaseException as exc:
                # Listing-limit refusal (or link finalize failure) must not leave a
                # half-published cache retryable as success via a second StopIteration.
                # Secondary Corruption/Truncated during link finalization after terminal
                # listing damage is swallowed inside _finalize_links so the recovered
                # prefix stays published.
                self._error = exc
                raise
            reader._raise_listing_error()
            raise StopIteration
        return member

    def _step_locked(self) -> ArchiveMember | None:
        """The member at this cursor, pulling up to it; ``None`` past an ended walk.

        Held under the walk lock. Other cursors (a second pass, a listing call under
        ``CONCURRENT``) may have pulled past this one, so the member is read from
        ``_listed`` when it is there. A walk discarded after a failure elsewhere and
        started over replays onto the same objects, so pulling up to this position
        again hands back the members this cursor has already yielded before its next.
        """
        reader = self._reader
        while self._pos >= len(reader._listed):
            # ``_walk_lock`` is held already (``__next__``).
            if reader._pull_members_locked(1) is None:
                return None
        member = reader._listed[self._pos]
        self._pos += 1
        reader._link_progressive_member(member)
        return member


class _TranslatedErrorBoundary:
    """``with``-boundary that applies ``_raise_translated`` to an escaping exception.

    A plain ``__exit__`` class (not a ``@contextmanager`` generator) so the exception
    handling is explicit: ``BaseException`` that is not an ``Exception`` always passes
    through untouched; an exception ``_raise_translated`` re-raises *unchanged* (already
    typed, or unrecognized by the translator) propagates as the original — with context
    stamped where applicable — and only a genuinely translated exception replaces it,
    chained via ``from``.
    """

    __slots__ = ("_member_name", "_reader", "_stamp_encryption")

    def __init__(
        self,
        reader: BaseArchiveReader,
        member_name: str | None,
        stamp_encryption: bool,
    ) -> None:
        self._reader = reader
        self._member_name = member_name
        self._stamp_encryption = stamp_encryption

    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> bool:
        if exc is None or not isinstance(exc, Exception):
            return False
        try:
            self._reader._raise_translated(
                exc,
                self._member_name,
                stamp_encryption=self._stamp_encryption,
            )
        except BaseException as raised:
            if raised is exc:
                # Already typed (stamped in place) or unrecognized: let the ORIGINAL
                # propagate from the with-body rather than re-raising from here, which
                # would tack an extra frame onto its traceback.
                return False
            raise


class _InternalMemberOpens:
    """``with``-boundary marking library-internal opens, exempt from the live-stream gate.

    A plain ``__enter__``/``__exit__`` class, matching ``_TranslatedErrorBoundary``
    above: this runs on every eager link-data read and every ``extract_all``, so it
    allocates one small object rather than a generator and a context manager per call.
    """

    __slots__ = ("_state",)

    def __init__(self, state: ReaderState) -> None:
        self._state = state

    def __enter__(self) -> None:
        self._state.begin_internal_opens()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._state.end_internal_opens()
