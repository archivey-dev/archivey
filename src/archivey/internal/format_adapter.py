"""The adapter between ``archivey.formats`` and the internal reader machinery.

A :class:`~archivey.formats.FormatHandler` (a plugin's, or a built-in format written
against the public API, such as ar or CPIO) becomes a reader in three steps:

1. **Registration.** :func:`register_plugin` (``archivey.formats.register_format``)
   checks the handler (:func:`_check_plugin`) and turns what it declares into an entry
   (:func:`entry_of`) like those of core's format table. :func:`register_entry` takes
   either one. It builds one :class:`ReadBackend` subclass (:func:`_backend_class`),
   whose class attributes carry the format, extensions, magic and probe, and registers
   it among the built-in backends for a format of archivey's own, and after them for
   any other, so a built-in signal always wins detection. A ``FormatPolicy(replace=…)``
   entry gets its class from :func:`replacement_backend`, which is never registered.
2. **Selection.** Detection names the format from the registered classes' magic,
   extensions and probes. ``open_archive`` (and ``ReaderContext.open_nested``) then
   get the class from ``registry.BackendRegistry.reader_for_format``, which returns
   the :func:`replacement_backend` class when the call's policy replaces the format.
3. **Opening.** :meth:`_PluginBackend.open_read` builds the adapter for the handler's
   shape. A format reader does not subclass :class:`BaseArchiveReader`: two adapter
   subclasses serve every one. :class:`IndexedReaderAdapter` implements the abstract
   reader methods by calling an :class:`~archivey.formats.IndexedReader`, and
   :class:`SequentialReaderAdapter` by walking a
   :class:`~archivey.formats.SequentialReader`. The walk, the passes, link handling,
   verification and extraction stay internal, and the handler reaches archivey's
   services (codecs, diagnostics, limits) through the
   :class:`~archivey.formats.ReaderContext` the adapter builds.

The file holds, in order: the shared adapter base, the indexed adapter,
the sequential adapter with the walk helpers it uses, then the backend class and the
registration functions. ``codec_adapter`` does the same for a
:class:`~archivey.formats.CodecHandler`.
"""

from __future__ import annotations

import bisect
import functools
import inspect
import io
import logging
import lzma
import sys
import threading
import weakref
from collections.abc import (
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import fields, replace
from typing import Any, BinaryIO, ClassVar, Literal, NoReturn, ParamSpec, TypeVar, cast

from archivey.config import ArchiveyConfig, DecoderLimits, ProcessIsolation
from archivey.cost import AccessCost, CostReceipt, ListingCost, StreamCapability
from archivey.detection_cost import BALANCED_BUDGET
from archivey.diagnostics import (
    DiagnosticCode,
    DiagnosticContext,
    _validate_code_context,
)
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    EncryptionError,
    PackageNotInstalledError,
    PluginError,
    ResourceLimitError,
    ResourceUnavailableError,
    TruncatedError,
    UnsupportedFeatureError,
    _UsageTypeError,
    _UsageValueError,
    exception_detail,
)
from archivey.formats import (
    FormatHandler,
    ForwardStream,
    Hasher,
    IndexedFormatHandler,
    IndexedReader,
    MemberData,
    MemberDigest,
    MemberRecord,
    MemberSpan,
    NeedsPassword,
    PasswordConfirmVerdict,
    ReaderArchiveInfo,
    ReaderContext,
    ReaderSource,
    ReadStream,
    SequentialFormatHandler,
    SequentialReader,
    WrapperStream,
    _FormatReader,
    _TakenBytes,
    _TakenLayer,
    _TakenView,
    _view_of_taken,
)
from archivey.internal import format_args
from archivey.internal.base_reader import (
    BaseArchiveReader,
    ReadBackend,
    reject_start_offset,
)
from archivey.internal.bomb_tracker import DecodeRatioGuard, ReadRatioTally
from archivey.internal.callback_scope import put_note, take_note
from archivey.internal.caller_stop import CallerStop, as_raised_to_caller, combined
from archivey.internal.config import (
    KeyDerivationBudget,
    check_decoder_memory,
    stream_config_from_archivey,
)
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.detection import INNER_CONTAINER_PROBE_BYTES
from archivey.internal.diagnostic_contexts import SalvageScanContext
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.discovery import PluginRefusedError
from archivey.internal.format_args import (
    add_plugin_spellings,
    plugin_spelling_clash,
)
from archivey.internal.format_table import HandlerEntry, load, replaceable_containers
from archivey.internal.link_target_data import (
    MAX_LINK_TARGET_BYTES,
    link_target_length,
)
from archivey.internal.logs import detection as detection_logger
from archivey.internal.member_reports import locked_link_target_report
from archivey.internal.naming import emit_member_name_normalized, normalize_member_name
from archivey.internal.nesting import MAX_NESTED_DEPTH, reading_inside
from archivey.internal.open_names import is_plugin_name
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import _PasswordCandidates, unverified_data_error
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.plugin_errors import name_plugin_error
from archivey.internal.plugin_passwords import (
    PluginPasswordBug,
    SavedWinner,
    resolve_request,
)
from archivey.internal.probe_verdict import PROBE_REJECTED, PROBE_VERDICTS, ProbeVerdict
from archivey.internal.providers import CORE_PROVIDER, check_new_provider, provider_name
from archivey.internal.reader_state import refuse_reentered_read
from archivey.internal.registry import BackendRegistry, ContentProbe, get_registry
from archivey.internal.remote import MAX_PENDING_HINTS
from archivey.internal.resource_usage import handler_name
from archivey.internal.salvage import (
    ARCHIVE_LAYER,
    QuietSalvageState,
    SalvageState,
    WalkSalvage,
    emit_salvage_unavailable,
    noting_search_limit,
    requesting_salvage,
)
from archivey.internal.salvage_segments import SalvageSegments, counts_exactly
from archivey.internal.sfx import (
    HitValidator,
    ScanNeedle,
    rebased_source,
    scan_miss_error,
    scan_reader_source,
)
from archivey.internal.source import ArchiveSource, seeks_to_end_are_cheap
from archivey.internal.streams.archive_stream import MemberStreamParts, RewindWarning
from archivey.internal.streams.blocks import BlockStream
from archivey.internal.streams.callers_source import (
    from_callers_source,
    from_source_callback,
    from_source_read,
)
from archivey.internal.streams.codecs import (
    Codec,
    CodecId,
    CodecParams,
    codec_for_stream_format,
    decode_lzma_filter_properties,
    open_codec_stream,
    single_file_codec,
    single_file_codecs,
)
from archivey.internal.streams.codecs.registry import save_codec_state
from archivey.internal.streams.decompressor_stream import StreamChecksumError
from archivey.internal.streams.helper_streams import PrefixedStream
from archivey.internal.streams.kept_errors import KeptError, is_failed_check
from archivey.internal.streams.read_hints import mark_read_span, read_span_hint
from archivey.internal.streams.readahead import ReadAheadStream
from archivey.internal.streams.respawn import RespawnStream
from archivey.internal.streams.streamtools import (
    CloseAlsoStream,
    DelegatingStream,
    FullCountStream,
    HandleLock,
    LockedStream,
    OneReadEachStream,
    OverReadError,
    ReadOnlyIOStream,
    SharedSource,
    SharedView,
    SlicingStream,
    check_read_size,
    is_seekable,
    read_arrived,
    read_exact,
    source_byte_size,
)
from archivey.internal.streams.streamtools.binaryio import (
    ReadableStream,
    read_blocking,
    read_within_reach,
)
from archivey.internal.streams.streamtools.kept import KeptBytes, read_keeping
from archivey.internal.streams.verification import (
    SpanningCheckError,
    ask_verification_proofs,
    mark_spanning_checksum,
    raise_member_level,
)
from archivey.internal.streams.verify import CustomDigests, hasher_factory
from archivey.internal.walk_handoff import MemberDataView
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveInfo,
    ArchiveInfoExtra,
    ArchiveMember,
    CompressionAlgorithm,
    ContainerFormat,
    HashAlgorithm,
    MagicSignature,
    MemberStreams,
    MemberType,
    MissingComponent,
    StreamFormat,
    Verification,
)


def _bounded(stream: object, size: int | None) -> bool:
    """Whether ``stream`` cannot return more than ``size`` bytes, so the overrun probe
    is not needed: a view or a block stream no longer than the member, which is what
    ``MemberData.bounded`` would say."""
    if size is None or not isinstance(stream, (SlicingStream, BlockStream)):
        return False
    length = stream.size
    return length is not None and length <= size


_STDLIB_IO_MODULES = frozenset({"io", "_io", "_pyio"})


# Cached by type: the ABC ``issubclass`` and the module-name check otherwise run on
# every member open (about 190-250 ns, against 70 cached). A process meets few stream
# types; past 64 the oldest is evicted and costs the plain check again.
@functools.lru_cache(maxsize=64)
def _type_reads_full(cls: type) -> bool:
    # A buffered stream from the ``io`` module itself only: a plugin's own
    # ``BufferedIOBase`` subclass inherits no promise about the ``read`` it wrote.
    module = cls.__module__
    # Two of archivey's own do not read full: a ``ReadStream`` is a base for a plugin's
    # raw stream (a ``WrapperStream`` used as it is reads what its inner one does), and
    # a ``prefixed_stream()`` hands on one read of its source at a time.
    if issubclass(cls, (ReadStream, PrefixedStream)):
        return False
    return module.startswith("archivey.") or (
        module in _STDLIB_IO_MODULES and issubclass(cls, io.BufferedIOBase)
    )


def _reads_full(stream: object) -> bool:
    """Whether ``stream.read(n)`` returns ``n`` bytes unless it ends, so a plugin's
    member stream needs no :class:`FullCountStream` in front of it.

    A buffered stream of the ``io`` module does (``io.BufferedReader``,
    ``io.BytesIO``); a plugin's own ``io.BufferedIOBase`` subclass is checked like any
    other stream. So does every stream archivey made, a
    ``ReaderSource.view()`` or a ``ReaderContext.decompress()`` result: the stream layer
    keeps that rule, and a short read from one is its end. Anything else may be an
    ``io.RawIOBase`` that stops a read early (at a block boundary, say), and the
    wrapper's cost when it does not is one call per read and no copy.
    """
    return _type_reads_full(type(stream))


# Methods that a package decodes, by name: they have no constant.
_LZ4 = CompressionAlgorithm("lz4")
_LZO = CompressionAlgorithm("lzo")

# The walk steps ``ReaderContext.hold()`` tells apart (``_PluginAdapter._walk_step``).
_LISTING = "listing"
_REWALK = "rewalk"


class _PluginAdapter(BaseArchiveReader):
    """What the adapters of both reader shapes share: the context, errors, digests,
    archive info and close."""

    _reader: _FormatReader

    @override
    def _note_reader_backend(self, format: ArchiveFormat) -> None:
        # Recorded once ``_plugin`` is set: the plugin, not archivey, reads the format.
        pass

    def __init__(
        self,
        plugin: FormatHandler,
        source: ArchiveSource,
        format: ArchiveFormat,
        streaming: bool,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
        passwords: _PasswordCandidates | None = None,
        supports_password: bool = False,
    ) -> None:
        # Until ``plugin.open()`` returns there is no reader, and only the plugin
        # translates errors (``_translate_exception``).
        self._reader_open = False
        super().__init__(
            format,
            streaming,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
        self._source = source
        # More than one only for a file cut into byte slices (``x.cpio.part01`` …),
        # joined before the plugin sees it.
        self._volume_count = source.volume_count
        self._plugin = plugin
        self._usage.note_backend("reader", handler_name(plugin), format.display_name)
        # The caller's ``fallback_encoding``, for a nested reader (``_open_nested``).
        self._encoding = encoding
        # Iterators ReaderContext.open_nested() returned, closed with the archive at the
        # latest.
        self._nested_iterators: weakref.WeakSet[Iterator[MemberSpan]] = (
            weakref.WeakSet()
        )
        # The ``take()`` streams that archivey reads for the plugin: one an inner
        # reader was given as it is (a pipe, where no view of the bytes can be had),
        # and one given to ``ReaderContext.decompress``, whose decoder reads it. The
        # plugin cannot end one of these itself (``_take_span_checked``).
        self._takes_given_inward: weakref.WeakSet[_TakenBytes] = weakref.WeakSet()
        # An indexed reader's inner archives (``_RECORDS_NESTS``): the members the
        # listing took from one, by member id, with the inner archive and the
        # member's place in it, so ``open_member`` reaches it again
        # (``_reopen_nested``). Until the listing names a member, its entry waits in
        # ``_nest_spans``, by the id() of the member object the span carried.
        self._nest_members: dict[int, tuple[_Nest, int]] = {}
        self._nest_spans: dict[int, tuple[ArchiveMember, _Nest, int]] = {}
        # While the plugin's ``open_member`` runs for a member listed from an inner
        # archive: that archive, the member's place in it, and the member.
        self._reopening: tuple[_Nest, int, ArchiveMember] | None = None
        # The inner archive a reopen read last, parked once its member's data was
        # closed, so the next member of the same inner archive further on carries
        # on from it instead of reading the inner archive again from its start.
        self._idle_nest: _NestWalk | None = None
        self._idle_nest_lock = threading.Lock()
        # The plugin may hold a handle of its own (a library over ``source.path``), so
        # under CONCURRENT every call into it, and every read of a stream it returned,
        # takes one lock (``_handle_guard``). The exception is ``translate_exception``,
        # which ``base_reader`` runs outside the lock. The views of ``ReaderSource``
        # need none, but archivey cannot tell which kind of reader it was given. A
        # random-access pass's stored member data read through the walk takes neither
        # (``_open_member_in_walk``): it reads archivey's own walk stream, not the
        # plugin, and the pass has the reader to itself. Decoded member data
        # (``MemberSpan.data``) is the plugin's stream, so it takes this lock too.
        if MemberStreams.CONCURRENT in member_streams:
            self._handle_lock = HandleLock(self._state.closing, refuse_reentered_read)
        # Views over a seekable source, when the reader shape uses them.
        self._shared: SharedSource | None = None
        # The member decoder config, as ZIP builds its own: the compressed bytes a
        # plugin hands ``decompress`` are the codec's whole input, so a byte after the
        # codec's end of stream is damage.
        self._decoder_config = replace(
            stream_config_from_archivey(
                self._config,
                streaming=streaming,
                seekable=MemberStreams.SEEKABLE in member_streams,
                usage=self._usage,
            ),
            refuse_input_after_end=True,
        )
        # The walk position of the member being listed: the id registration will
        # stamp on it, for a report made before it is yielded.
        self._walk_index = 0
        # Which walk is taking a step, for ``ReaderContext.hold()`` (``_hold``):
        # ``_LISTING`` charges the listing, ``_REWALK`` (a walk started over to reach
        # member data) charges nothing, and ``None`` (no step) is a plugin bug.
        self._walk_step: str | None = None
        # Reports on a member being listed, held until it is yielded and named
        # (``_send_held_reports``), by the member's id(): each sends one, naming the
        # member as it is named when called, with the member id it is given.
        self._held_reports: dict[int, list[Callable[[int | None], None]]] = {}
        # The caller's ``password=``, for a plugin that hands over ``NeedsPassword``
        # requests (``_resolve``). Only a format that supports passwords gets it. The
        # backend says so, not the handler: a package may say it in its manifest alone.
        self._supports_password = supports_password
        self._passwords = passwords if supports_password else None
        if self._passwords is not None:
            self._watch_provider_reentry(self._passwords.in_provider_call_on)
        # The password that won each request, by where the request came from (a
        # member, the handler's open, the k-th request of a walk) and its place in
        # a ``then`` chain, so a repeat of the request (a rewalk, a respawn) tries it
        # first. Dropped at close.
        self._saved_winners: dict[tuple[object, ...], SavedWinner] = {}
        # How many requests each running walk has yielded, for those keys.
        self._walk_requests: weakref.WeakKeyDictionary[Iterator[object], int] = (
            weakref.WeakKeyDictionary()
        )
        # One budget for every key derivation the reader runs, built before the
        # plugin's open so a check at open charges it too.
        self._kdf_budget = KeyDerivationBudget(config.decoder_limits)
        self._usage.watch_key_derivation(self._kdf_budget)
        context = ReaderContext(
            encoding=encoding,
            archive_name=archive_name,
            config=config,
            decompress=self._decompress,
            report=self._report,
            link_target_unavailable=self._link_target_unavailable,
            hold=self._hold,
            charge_metadata=self._charge_metadata,
            open_nested=self._open_nested,
            usage=self._usage,
            charge_key_derivation=self._charge_key_derivation,
        )
        context._nest = self._nest
        context._decompress_block = self._decompress_block
        context._check_codec_library = self._check_codec_library
        if self._decompressed_counter is not None:
            context._count_decoded = self._decompressed_counter.add
        context._spanning_check = self._new_spanning_check
        # The reader's own passes for checks no member read reaches
        # (``ReaderContext._spanning_pass``), run by ``verify_all()``.
        self._spanning_passes: list[Callable[[], None]] = []
        # The members whose read failed in the ``verify_all()`` running a pass: a
        # check that passes does not raise them (``SpanningCheck.passed``).
        self._failed_reads: frozenset[int] = frozenset()
        context._spanning_pass = self._spanning_passes.append
        # Only verify_all() runs the passes (``_run_spanning_passes``).
        context._checkpoint = functools.partial(self._state.check_open, "verify_all()")
        # Once close() has torn the reader down, what the context would use is given
        # back; during the teardown the plugin's own close() may still use it.
        context._closed = self._state.teardown_complete
        context._keep_metadata = self._listing_tracker.keep
        if self._listing_decode is not None:
            context._listing_draw = self._listing_decode.draw
        # Its speedups' decoder children are given back at close, or here when the
        # open fails: a traceback can keep what the reader made alive.
        self._reader_context = context
        try:
            self._reader = self._open_reader(context)
        except BaseException:
            context._release_kernels()
            raise
        self._reader_open = True
        # What kept the first ``info`` from being published at open
        # (``_validate_at_open``), if anything.
        self._info_open_error: KeptError | None = None

    def _open_reader(self, context: ReaderContext) -> _FormatReader:
        """Call the plugin's ``open``, and check what it returned."""
        raise NotImplementedError

    @override
    def _validate_at_open(self) -> None:
        super()._validate_at_open()
        # Publish the first ``info`` now, so one read inside a callback (which may
        # run under the plugin's handle lock) has a snapshot to answer. A plugin whose
        # ``archive_info()`` fails still opens: the first live ``info`` raises it.
        try:
            self._info_snapshot = self._get_archive_info()
        except Exception as exc:  # noqa: BLE001 - raised again by the first live info
            self._info_open_error = KeptError.of(exc)

    @override
    def _info_unpublished_in_callback(self) -> ArchiveInfo:
        # Never call the plugin's archive_info() here, in either mode: the call that
        # ran this callback may hold the plugin's handle lock, or be inside a plugin
        # method (an archive_info() whose source read runs the callback) that is not
        # re-entrant. Nothing is published only when it failed at open, so raise
        # that failure again.
        kept = self._info_open_error
        if kept is not None:
            kept.raise_again()
        return self._get_archive_info()

    def _charge_key_derivation(self, rounds: int) -> None:
        """``ReaderContext.charge_key_derivation``: the reader's one budget."""
        self._kdf_budget.spend(
            rounds, what=f"{self._format.display_name} key derivation"
        )

    def _watch_unlocked(
        self,
        stream: BinaryIO,
        member: ArchiveMember,
        verdict: list[PasswordConfirmVerdict | None],
    ) -> tuple[BinaryIO, Callable[[CorruptionError], ArchiveyError]]:
        """``stream``, unlocked with ``verdict[0]``, watched while that verdict is
        ``INCONCLUSIVE``: closed before its digest, it reports
        ``ENCRYPTED_MEMBER_UNVERIFIED``, and data that fails its size or digest
        raises the wrong-password-or-damage ``EncryptionError``. ``verdict`` is a
        cell a respawn of the stream updates."""

        def in_doubt() -> Literal["weak_open_check"] | None:
            if verdict[0] is PasswordConfirmVerdict.INCONCLUSIVE:
                return "weak_open_check"
            return None

        def digest_error(mismatch: CorruptionError) -> ArchiveyError:
            if verdict[0] is not PasswordConfirmVerdict.INCONCLUSIVE:
                return mismatch
            return unverified_data_error(
                f"{quoted(member.name)} does not match its size or checksum: the "
                f"password may be wrong, or the data damaged"
            )

        watched = self._watch_unverified_read(
            stream,
            member,
            size=member.size,
            check=in_doubt,
            format_label=self._format.display_name,
            digest="checksum",
            why="the password was accepted on a check that could not confirm it",
        )
        return watched, digest_error

    @contextmanager
    def _unguarded(self) -> Generator[None]:
        """Let go of the handle lock this thread holds while the password provider
        runs, and take it again after: the provider may open another member.

        The adapter fields a plugin step sets for its own calls are put back after:
        while the lock is let go, another thread's step may set and clear them (a
        data walk's ``_walk_step``)."""
        lock = self._handle_lock
        saved = (self._walk_step, self._reopening)
        try:
            if lock is None:
                yield
                return
            lock.release()
            try:
                yield
            finally:
                lock.acquire()
        finally:
            self._walk_step, self._reopening = saved

    def _resolve(
        self,
        request: NeedsPassword[Any, Any],
        *,
        key: tuple[object, ...],
        run: Callable[[Callable[[], _T]], _T],
        allow_provider: bool,
        method: str,
        winners: dict[tuple[object, ...], SavedWinner] | None = None,
    ) -> tuple[Any, PasswordConfirmVerdict]:
        """Resolve one request handed over by ``method``: ``(unlocked, verdict)``.

        Runs under the plugin's guards; the provider runs with the handle lock let
        go (``_unguarded``). The winner is kept under ``key`` for a repeat.

        ``winners`` are the winners of one open's data: a member handle's, or a
        walk's. A fresh open (``allow_provider``) records its winner there as well
        as reader-wide. A replacement open tries the winner recorded there first,
        and records nothing reader-wide: its data must come from the password the
        stream it replaces read with, even when another open has since saved a
        different one for the same request."""
        owner = f"{type(self._reader if self._reader_open else self._plugin).__name__}"
        if not self._supports_password:
            raise self._plugin_error(
                f"{owner}.{method} handed over a NeedsPassword, but its format does "
                "not take passwords (`password` in the manifest, `supports_password` "
                "on a registered handler)"
            )
        if (
            not isinstance(request.what, str)
            or not callable(request.check)
            or (request.full_check is not None and not callable(request.full_check))
        ):
            raise self._plugin_error(
                f"{owner}.{method} handed over a NeedsPassword whose what is not "
                f"a str or whose check is not callable"
            )
        saved = self._saved_winners.get(key)
        if winners is not None and not allow_provider:
            saved = winners.get(key, saved)
        try:
            resolution = resolve_request(
                what=request.what,
                check=request.check,
                full_check=request.full_check,
                member=request.member,
                passwords=self._passwords,
                run=run,
                unguarded=self._unguarded,
                allow_provider=allow_provider,
                saved=saved,
                owner=owner,
            )
        except PluginPasswordBug as exc:
            raise self._plugin_error(str(exc)) from None
        if winners is not None:
            winners[key] = resolution.winner
        if winners is None or allow_provider:
            self._saved_winners[key] = resolution.winner
        return resolution.unlocked, resolution.verdict

    def _resolve_returned(
        self,
        result: object,
        *,
        key: tuple[object, ...],
        run: Callable[[Callable[[], _T]], _T],
        allow_provider: bool,
        method: str,
        winners: dict[tuple[object, ...], SavedWinner] | None = None,
    ) -> object:
        """``result`` of ``method``, with every request it returned resolved: each
        ``then`` is called with its winner, and may return another request.
        ``winners`` as ``_resolve`` takes them."""
        index = 0
        while isinstance(result, NeedsPassword):
            request = cast("NeedsPassword[Any, Any]", result)
            then = request.then
            if not callable(then):
                raise self._plugin_error(
                    f"{method} returned a NeedsPassword with no then: a returned "
                    f"request needs one"
                )
            unlocked, verdict = self._resolve(
                request,
                key=(*key, index),
                run=run,
                allow_provider=allow_provider,
                method=method,
                winners=winners,
            )
            result = run(functools.partial(then, unlocked, verdict))
            index += 1
        return result

    def _new_spanning_check(self, key: object) -> SpanningCheck:
        """``ReaderContext._spanning_check()``: a check over several members' data
        that the reader runs itself, named ``key``."""
        return SpanningCheck(self, key)

    @override
    def _run_spanning_passes(self, failed: frozenset[int]) -> None:
        if not self._spanning_passes:
            return
        self._failed_reads = failed
        try:
            for run in self._spanning_passes:
                with self._translated_errors(), self._handle_guard():
                    run()
        finally:
            self._failed_reads = frozenset()

    def _wrong_reader(self, reader: object, method: str, noun: str) -> NoReturn:
        # Every interface check raises ``PluginError``, wherever it runs.
        raise self._plugin_error(
            f"{type(self._plugin).__name__}.{method}() returned "
            f"{type(reader).__name__}, not {noun}"
        )

    def _refuse_codec_off_by_policy(self, method: object) -> None:
        """Refuse a codec ``config.formats`` turns off, before its code runs."""
        if not isinstance(method, (StreamFormat, CompressionAlgorithm)):
            return
        refusal = self._config.formats._codec_refusal(method)
        if refusal is not None:
            raise UnsupportedFeatureError(
                refusal, source_format=self._format, archive_name=self._archive_name
            )

    def _decompress(
        self,
        data: BinaryIO,
        method: CompressionAlgorithm | StreamFormat,
        size: int | None,
        properties: bytes | None,
        one_stream: bool = False,
        *,
        block: bool = False,
    ) -> BinaryIO:
        """``ReaderContext.decompress``: ``data`` through archivey's codec layer.

        ``one_stream`` keeps the member decoder config's ``refuse_input_after_end``
        for a stream format too, and bzip2 and LZMA Alone end at their first stream.
        ``block`` is :meth:`_decompress_block`'s: ``LZ4`` is then one raw block."""
        taken = data if isinstance(data, _TakenBytes) else None
        # Full-count here, where a plugin's stream enters the codec layer: STORED hands
        # it straight through, and no codec below would refuse an over-read for it.
        data = _full_count(data)
        whole_file = not one_stream
        call = "decompress_block" if block else "decompress"
        self._refuse_codec_off_by_policy(method)
        is_stream = isinstance(method, StreamFormat)
        if one_stream and is_stream and method not in _ONE_STREAM_FORMATS:
            raise UnsupportedFeatureError(
                f"ReaderContext.{call}(one_stream=True) does not decode "
                f"{method.name}: its decoder cannot refuse bytes after its end",
                source_format=self._format,
                archive_name=self._archive_name,
            )
        codec: CodecId | None
        if is_stream:
            try:
                codec = codec_for_stream_format(method)
            except KeyError:
                codec = None
        elif block and method == _LZ4:
            codec = Codec.LZ4_BLOCK
        else:
            codec = _PLUGIN_CODECS.get(method)
        if codec is None:
            raise UnsupportedFeatureError(
                f"ReaderContext.{call}() does not decode {method.name}",
                source_format=self._format,
                archive_name=self._archive_name,
            )
        params = self._codec_params(
            codec, method, size, properties, is_stream=is_stream and whole_file
        )
        # Per call, as ZIP fills them per member (``_member_decoder_config``): the
        # output size, and the input size while ``data`` is at its start. The
        # accelerators choose by them, and rapidgzip's length check needs the first.
        changes: dict[str, Any] = {"expected_decompressed_size": size}
        if is_stream and whole_file:
            # A whole stream reads as a file of its format does: bytes after its end
            # are reported (``ARCHIVE_TRAILING_DATA``), not refused. Most stream
            # codecs have no refusal; the report is what they all share.
            changes["refuse_input_after_end"] = False
            changes["report_trailing_data"] = True
        if not is_seekable(data) or data.tell() == 0:
            input_size = source_byte_size(data)
            if input_size is not None:
                changes["compressed_input_size"] = input_size
        decoded = open_codec_stream(
            codec,
            data,
            config=copy_with(self._decoder_config, **changes),
            params=params,
            collector=self._diagnostics_collector,
        )
        if taken is not None:
            # The decoder reads the take from here on, and how far is not the
            # plugin's to say (``_take_span_checked``). Only now: a refusal above
            # opened no decoder, and the take is still the plugin's to finish.
            self._takes_given_inward.add(taken)
        # A decoder over a view reads the view's span.
        hint = read_span_hint(data)
        if hint is not None:
            mark_read_span(decoded, hint)
        return decoded

    def _check_codec_library(self, method: CompressionAlgorithm) -> None:
        """``ReaderContext.check_compression_allowed`` past the policy:
        ``PackageNotInstalledError`` when the library ``method`` decodes with is
        missing or the policy turns it off, as the decode itself would raise it.

        For ``LZ4`` it asks for ``lz4.block`` only, what a raw block needs (SquashFS
        asks at open, then decodes blocks); a frame decode also needs ``lz4.frame``,
        which ``decompress()`` itself asks for."""
        codec: CodecId | None
        if method == _LZ4:
            codec = Codec.LZ4_BLOCK
        else:
            codec = _PLUGIN_CODECS.get(method)
        if codec is None:
            return
        from archivey.internal.streams.codecs.registry import stream_codec

        try:
            sc = stream_codec(codec)
        except KeyError:
            return
        excluded = self._config.formats._libraries_off
        if not sc.available(excluded):
            error = sc._missing(f"{method.name} data", excluded=excluded)
            error.archive_name = self._archive_name
            raise error

    def _decompress_block(
        self,
        data: bytes,
        method: CompressionAlgorithm | StreamFormat,
        size: int,
        one_stream: bool,
    ) -> bytes:
        """``ReaderContext.decompress_block``: one block, held whole, decoded to at
        most ``size`` bytes (its ``max_size``)."""
        if method in (CompressionAlgorithm.LZMA, CompressionAlgorithm.LZMA2):
            # Raw LZMA needs properties the call cannot carry.
            raise self._plugin_error(
                f"decompress_block() does not take {method.name}, whose data needs "
                "properties; use decompress()"
            )
        # The block is held whole: up to ``size`` decoded bytes in memory, whatever
        # the method, so ``size`` is refused above max_decoder_memory before the decode.
        check_decoder_memory(
            size,
            limits=self._decoder_config.decoder_limits,
            what="the decoded block size",
            usage=self._usage,
        )
        # Only raw LZO1X and a raw LZ4 block take the size, as the most they decode
        # to; another method's ``size`` is an exact length (raw LZMA1 ends there).
        sized = method in (_LZO, _LZ4)
        with self._decompress(
            io.BytesIO(data),
            method,
            size if sized else None,
            None,
            one_stream,
            block=True,
        ) as decoded:
            try:
                out = decoded.read(size + 1)
                # A codec reports a cut stream or a bad check value on the read after
                # its data ends, so read on until it ends.
                while len(out) <= size and (more := decoded.read(size + 1 - len(out))):
                    out += more
            except TruncatedError as exc:
                # The block was handed over whole: a stream that stops early means a
                # damaged block, not a cut-off one.
                raise CorruptionError(str(exc)) from None
        if len(out) > size:
            raise CorruptionError(f"a block decodes to more than {size} bytes")
        return out

    def _codec_params(
        self,
        codec: CodecId,
        method: CompressionAlgorithm | StreamFormat,
        size: int | None,
        properties: bytes | None,
        *,
        is_stream: bool,
    ) -> CodecParams:
        """The codec parameters for one ``decompress`` call: what ``codec`` needs
        beyond the bytes, read from the call's ``size`` and ``properties``.
        ``is_stream`` says ``method`` is a stream format read as a whole file
        (``decompress``), not a member's method or a stream format read with
        ``one_stream``."""
        # A bzip2 member is one stream, as in ZIP and 7z: a further stream after its
        # end is refused. So is LZMA Alone, which has no further streams of its own,
        # read with ``one_stream`` (a XAR member). Zstd and LZ4 data
        # may be several frames, read together (RFC 8878, the LZ4 frame format), and xz
        # several streams with their padding, as a ZIP xz member may. A stream format
        # read as a file (``decompress``) is read as a file of that format is, so a
        # ``.bz2`` stream may hold several, as bzip2 itself decodes them.
        params = CodecParams(
            single_stream=not is_stream and codec in (Codec.BZIP2, Codec.LZMA_ALONE)
        )
        if isinstance(method, StreamFormat) and is_plugin_name(method):
            # A registered codec parses its own properties (``CodecCall``).
            params = CodecParams(unpack_size=size, properties=properties)
        if codec is Codec.LZMA or codec is Codec.LZMA2:
            want = 5 if codec is Codec.LZMA else 1
            if properties is None or len(properties) != want:
                raise CorruptionError(
                    f"{method.name} needs {want} bytes of properties, got "
                    f"{'none' if properties is None else len(properties)}",
                    source_format=self._format,
                    archive_name=self._archive_name,
                )
            what = f"{self._format.display_name} {method.name} member"
            filter_id = lzma.FILTER_LZMA1 if codec is Codec.LZMA else lzma.FILTER_LZMA2
            # Its own params, with no ``single_stream``: raw LZMA needs none.
            params = CodecParams(
                filters=[
                    decode_lzma_filter_properties(filter_id, properties, what=what)
                ],
                # Raw LZMA1 may have no end marker: it stops at the stored size.
                unpack_size=size if codec is Codec.LZMA else None,
            )
        if codec is Codec.LZO:
            if size is None:
                raise UnsupportedFeatureError(
                    "ReaderContext.decompress() needs size= for LZO: raw LZO1X does "
                    "not store its decoded length",
                    source_format=self._format,
                    archive_name=self._archive_name,
                )
            params = CodecParams(unpack_size=size)
        if codec is Codec.LZ4_BLOCK:
            params = CodecParams(unpack_size=size)
        return params

    def _member_id(self, member: ArchiveMember | None) -> int | None:
        """The id a report on ``member`` carries: its registered id once listed,
        else the walk position it is about to be listed at."""
        if member is None:
            return None
        return member._member_id if member._member_id is not None else self._walk_index

    def _report(
        self,
        code: DiagnosticCode,
        message: str,
        details: DiagnosticContext,
        member: ArchiveMember | None,
    ) -> None:
        """``ReaderContext.report``: one diagnostic, with the archive and member filled
        in."""
        if code is DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE:
            raise self._plugin_error(
                "report SYMLINK_TARGET_UNAVAILABLE with "
                "ReaderContext.link_target_unavailable()"
            )
        try:
            _validate_code_context(code, details)
        except ValueError as exc:
            raise self._plugin_error(f"ReaderContext.report(): {exc}") from None
        if self._walk_step == _REWALK and getattr(
            self._reader, "data_on_demand", False
        ):
            # A walk that lists from a header (``SequentialReader.data_on_demand``)
            # reports, started over, only what the listing walk reported already.
            return
        if member is None:
            self._send_report(code, message, details, None, None)
        elif self._walk_step == _REWALK:
            # A walk started over yields fresh members under their stored names:
            # report on the one the listing named.
            name = normalize_member_name(
                member.name, member.type, backslash_is_separator=False
            )
            listed = self._listed_named(name)
            member_id = listed[0]._member_id if len(listed) == 1 else None
            self._send_report(code, message, _named(details, name), member, member_id)
        elif not self._hold_report(
            member,
            lambda member_id: self._send_report(
                code, message, _named(details, member.name), member, member_id
            ),
        ):
            self._send_report(code, message, details, member, self._member_id(member))

    def _hold_report(
        self, member: ArchiveMember, send: Callable[[int | None], None]
    ) -> bool:
        """Hold ``send`` until ``member`` is yielded, if the listing has not yielded
        it yet: until then it is not named as callers see it. ``send`` takes the
        member's id, ``None`` for a member never yielded."""
        if member._member_id is not None or self._walk_step != _LISTING:
            return False
        self._held_reports.setdefault(id(member), []).append(send)
        return True

    def _send_report(
        self,
        code: DiagnosticCode,
        message: str,
        details: DiagnosticContext,
        member: ArchiveMember | None,
        member_id: int | None,
    ) -> None:
        """Emit one diagnostic, filling in the archive name and member id where the
        plugin left them ``None``."""
        fill: dict[str, object] = {}
        own = vars(details)  # without the shared fields this kind of context lacks
        if own.get("archive_name", "") is None:
            fill["archive_name"] = self._archive_name
        if own.get("member_id", "") is None and member_id is not None:
            fill["member_id"] = member_id
        self._diagnostics_collector.emit(
            code=code,
            message=message,
            context=_with_fields(details, fill),
            member=member,
            attach_to_member=member is not None,
        )

    def _send_held_reports(self, member: ArchiveMember) -> None:
        """Send the reports held for ``member`` (``_hold_report``), now that archivey
        has named it and the walk is at it."""
        sends = self._held_reports.pop(id(member), ())
        if sends:
            member_id = self._member_id(member)
            for send in sends:
                send(member_id)

    def _send_unyielded_reports(
        self, *, may_raise: bool, damage: BaseException | None = None
    ) -> None:
        """Send the reports held for members the walk never yielded, under the names
        the reader gave them and with no member id: archivey listed no such member.

        A report the caller's policy raises on raises only when ``may_raise`` (the
        walk ended normally). On a walk closed part-way, or ended by an error, the
        report is still recorded, but its raise is dropped: it would replace the
        error, or be lost in a generator's close. A caller's stop is the exception:
        on a walk that ``damage`` ended it is raised, with the damage as a note
        (``caller_stop``). Only a walk closed part-way drops it: the caller has
        already stopped there."""
        with self._diagnostics_collector.deferring_raises() as first_held:
            while self._held_reports:
                _key, sends = self._held_reports.popitem()
                for send in sends:
                    send(None)
        held = first_held()
        if held is None:
            return
        if may_raise:
            raise held
        if isinstance(held, CallerStop) and damage is not None:
            raise combined(held, damage, "the walk also ended on damage")

    def _name_member(self, member: ArchiveMember, index: int) -> None:
        """Give a listed member the name callers see, and send what was reported on
        it before. A hard link's target is normalized at registration, as for every
        reader (``BaseReader._register_member``)."""
        presented = member.name
        member.name = normalize_member_name(
            presented, member.type, backslash_is_separator=False
        )
        _settle_data_fields(member)
        self._send_held_reports(member)
        self._report_listed(member, presented, index)

    def _refuse_listed_twice(self, member: ArchiveMember, index: int) -> None:
        """Raise when the ``member`` object is listed already at a place other than
        ``index``. Called before anything is written to it: the caller may hold it."""
        if (
            member._archive_id == self._archive_id
            and member._member_id is not None
            and member._member_id != index
        ):
            # Listed already at another place: registering it again would move that
            # entry's identity and data to this one (DR-1). A walk started over
            # pulls the same object onto the same place, which is fine.
            raise self._plugin_error(
                f"{type(self._reader).__name__} listed the same ArchiveMember "
                f"object twice ({quoted(member.name)}, at {member._member_id} and "
                f"{index}); each member needs an object of its own"
            )

    @override
    def _iter_members(self) -> Iterator[ArchiveMember]:
        ended = False
        damage: BaseException | None = None
        try:
            yield from self._walk_members()
            ended = True
        except StreamChecksumError as e:
            # The codec reported its checksum failing (gzip, zlib, lzip, zstd, LZ4):
            # it stays the ceiling of the members it covers, which verify_all()
            # returns. An xz or bzip2 check failure reads as damage, handled below.
            self._spanning_check_ran("codec")
            damage = e
            raise
        except SpanningCheckError as e:
            # A check the reader ran failed (``SpanningCheck.failed``), which records
            # the members it covers itself.
            damage = e
            raise
        except ArchiveyError as e:
            # Damage ended the walk before the outer codec's end, so its checksum
            # cannot run. Damage does not lower ``verifiable``: the members only that
            # checksum covers are failures of verify_all() instead.
            self._note_spanning_unreachable("codec", self._listed, e)
            damage = e
            raise
        except Exception as e:
            damage = e
            raise
        finally:
            # Members held and never yielded stop counting with the walk that held
            # them, however it ends: at its end, on damage, or closed part-way.
            self._listing_tracker.release_held()
            self._send_unyielded_reports(may_raise=ended, damage=damage)

    def _walk_members(self) -> Iterator[ArchiveMember]:
        """The listing walk of the reader's shape (``_iter_members``)."""
        raise NotImplementedError

    def _close_steps(
        self, steps: Iterator[object], guard: AbstractContextManager[object]
    ) -> None:
        """Close the plugin's walk when the listing stops before its end: closed
        part-way, or ended by an error. Closing archivey's own generator does not
        close it on every interpreter (PyPy's collector does, later), so its
        ``finally`` blocks would run after the archive closed. An error from it is
        dropped: on a walk an error ended, that error stands; on one the caller
        stopped, nothing is raised or reported, as when the collector closed it."""
        close = getattr(steps, "close", None)
        if close is not None:
            with suppress(Exception), guard:
                close()

    def _walk_next(
        self,
        steps: Iterator[object],
        step: str = _LISTING,
        *,
        allow_provider: bool = True,
        winners: dict[tuple[object, ...], SavedWinner] | None = None,
    ) -> object:
        """The next step of a walk, or ``_END`` once it ends: the listing's, during
        which a ``hold()`` is charged, or with ``step=_REWALK`` a data walk's, during
        which it is not.

        A ``NeedsPassword`` the walk yields is resolved here and its winner sent back
        into the walk, which goes on to its next step. The k-th request of a walk is
        keyed by k, so a walk started over tries the same winners first. With
        ``allow_provider=False`` (a walk stepped inside a member's read) the provider
        is not asked. ``winners`` are the walk's own (``_Walk.winners``), as
        ``_resolve`` takes them."""
        self._walk_step = step
        try:
            item = next(steps, _END)
            while isinstance(item, NeedsPassword):
                request = cast("NeedsPassword[Any, Any]", item)
                if request.then is not None:
                    raise self._plugin_error(
                        "a walk yielded a NeedsPassword with then: a yielded "
                        "request gets its winner back from the yield instead"
                    )
                send = getattr(steps, "send", None)
                if send is None:
                    raise self._plugin_error(
                        "a NeedsPassword was yielded by an iterator that is not a "
                        "generator, so its winner cannot be sent back"
                    )
                index = self._walk_requests.get(steps, 0)
                self._walk_requests[steps] = index + 1
                try:
                    outcome = self._resolve(
                        request,
                        key=("walk", index, 0),
                        run=_call,
                        allow_provider=allow_provider,
                        method="walk()",
                        winners=winners,
                    )
                except BaseException:
                    # The walk waits at its yield for a winner it will never get:
                    # close it now, so its own cleanup runs before the error leaves.
                    # A failing cleanup must not replace the error being raised.
                    close = getattr(steps, "close", None)
                    if close is not None:
                        with suppress(Exception):
                            close()
                    raise
                try:
                    item = send(outcome)
                except StopIteration:
                    item = _END
            return item
        finally:
            self._walk_step = None

    def _hold(self, member: ArchiveMember, reason: str | None) -> None:
        """``ReaderContext.hold()``: charge a held member to the listing's limits.
        A walk started over to reach member data was listed already: no charge."""
        step = self._walk_step
        if step is None:
            raise self._plugin_error(
                "ReaderContext.hold() counts a member only while walk() or "
                "iter_members() is listing it"
            )
        if step == _REWALK:
            return
        if not isinstance(member, ArchiveMember):
            raise self._plugin_error(
                f"ReaderContext.hold() takes an ArchiveMember, not "
                f"{type(member).__name__}"
            )
        try:
            self._listing_tracker.hold_member(
                member, reason or "members held back by the reader"
            )
        except ValueError:
            raise self._plugin_error(
                f"ReaderContext.hold(): {quoted(member.name)} is held already"
            ) from None

    def _charge_metadata(self, nbytes: int, what: str) -> None:
        """``ReaderContext.charge_metadata()``: charge the listing for what the walk
        keeps. A walk started over to reach member data was charged already."""
        step = self._walk_step
        if step is None:
            raise self._plugin_error(
                "ReaderContext.charge_metadata() counts bytes only while walk() or "
                "iter_members() is listing"
            )
        if step == _REWALK:
            return
        if not isinstance(nbytes, int) or isinstance(nbytes, bool) or nbytes < 0:
            raise self._plugin_error(
                "ReaderContext.charge_metadata() takes a size of 0 or more, got "
                f"{nbytes!r}"
            )
        self._listing_tracker.charge_walk(nbytes, what)

    # Whether the listing keeps where each member from an inner archive came from, so
    # ``open_member`` can read it again (an indexed reader; a sequential one reaches
    # inner data by walking again).
    _RECORDS_NESTS: ClassVar[bool] = False

    def _open_nested(self, data: BinaryIO, fmt: ArchiveFormat) -> Iterator[MemberSpan]:
        """``ReaderContext.open_nested()``: archivey's reader for ``fmt`` over
        ``data``, working for this reader."""
        reopen = self._reopening if self._walk_step is None else None
        if self._walk_step is None and reopen is None:
            raise self._plugin_error(
                "ReaderContext.open_nested() reads an inner archive only while walk() "
                "or iter_members() is listing, or while open_member() opens a member "
                "listed from an inner archive"
            )
        if not isinstance(fmt, ArchiveFormat):
            raise self._plugin_error(
                f"ReaderContext.open_nested() takes an ArchiveFormat, not "
                f"{type(fmt).__name__}"
            )
        registry = get_registry()
        policy = self._config.formats
        refusal = policy._nested_refusal(fmt)
        if refusal is not None:
            raise UnsupportedFeatureError(refusal, source_format=fmt)
        backend_cls = registry.reader_for_format(
            fmt,
            replacement=policy._replacement_for(fmt),
            excluded=policy._libraries_off,
            chosen_codec=policy._codec_for(fmt.stream),
        )
        if not (
            backend_cls.SUPPORTS_STREAMING_NON_SEEKABLE
            and backend_cls.PIPE_MEMBERS_COMPLETE
        ):
            raise UnsupportedFeatureError(
                f"{fmt.display_name} cannot be read inside another archive: it needs "
                "a seekable source",
                source_format=fmt,
            )
        if self._nest_level >= MAX_NESTED_DEPTH:
            raise UnsupportedFeatureError(
                f"{fmt.display_name} archive nested more than {MAX_NESTED_DEPTH} "
                "archives deep",
                source_format=fmt,
            )
        if reopen is not None:
            nest, place, listed = reopen
            return self._reopen_nested(backend_cls, data, fmt, nest, place, listed)
        nest = (
            _Nest(self._walk_index)
            if self._RECORDS_NESTS and self._walk_step == _LISTING
            else None
        )
        # A walk started over to reach member data builds the inner reader again:
        # it salvages as the listing's did, and repeats none of its salvage records.
        # So does every walk of a reader that is itself built again: its own listing
        # walk reads what the first such reader's listing reported.
        spans = self._nested_spans(
            backend_cls,
            data,
            fmt,
            first=self._walk_index,
            nest=nest,
            repeat=self._salvage_mode.repeat or self._walk_step != _LISTING,
        )
        self._nested_iterators.add(spans)
        return spans

    def _reopen_nested(
        self,
        backend_cls: type[ReadBackend],
        data: BinaryIO,
        fmt: ArchiveFormat,
        nest: _Nest,
        place: int,
        listed: ArchiveMember,
    ) -> Iterator[MemberSpan]:
        """``open_nested()`` from ``open_member()``: the one span of ``listed``, the
        member at ``place`` in the inner archive ``nest``, read again.

        The inner reader reads its archive forward to the member, as the listing did,
        and what it reports on the way is dropped: the listing delivered it. A parked
        walk of the same inner archive that is not past the member carries on instead,
        so a pass over the members in order reads each inner archive once."""
        with self._idle_nest_lock:
            walk, self._idle_nest = self._idle_nest, None
        if walk is not None and (walk.nest is not nest or walk.next_index > place):
            walk.close()
            walk = None
        if walk is None:
            # The walk owns ``data`` now, as the branch below does by closing it:
            # ``open_member`` cannot close what the walk still reads.
            spans = _closing_data(
                self._nested_spans(
                    backend_cls, data, fmt, first=nest.first, muted=True, repeat=True
                ),
                data,
            )
            self._nested_iterators.add(spans)
            walk = _NestWalk(nest, spans)
        else:
            # The parked walk reads the inner archive already.
            data.close()
        try:
            while True:
                span = next(walk.spans, None)
                if span is None:
                    raise CorruptionError(
                        f"reading the {fmt.display_name} archive again ended before "
                        f"{quoted(listed.name)}"
                    )
                index = walk.next_index
                walk.next_index += 1
                if index == place:
                    break
                if span.data is not None:
                    # Read past as the listing read past it: nothing to report again.
                    with self._diagnostics_collector.muted():
                        span.data.close()
        except BaseException:
            walk.close()
            raise
        found = span.data
        if found is None:
            self._park_nest_walk(walk)
            return iter((span._replace(data=io.BytesIO(b"")),))
        if isinstance(found, _NestedData):
            # What the inner reader attaches while the data is read reaches the
            # member the caller holds.
            found.attach_to(listed)
        # Once closed, the inner archive's walk is free for the next member.
        stream = CloseAlsoStream(
            cast(BinaryIO, found), functools.partial(self._park_nest_walk, walk)
        )
        return iter((span._replace(data=stream),))

    def _park_nest_walk(self, walk: _NestWalk) -> None:
        """Keep ``walk`` for the next reopen, now that its member's data is closed."""
        with self._idle_nest_lock:
            if self._idle_nest is None and self._reader_open:
                self._idle_nest = walk
                return
        walk.close()

    def _nested_spans(
        self,
        backend_cls: type[ReadBackend],
        data: BinaryIO,
        fmt: ArchiveFormat,
        *,
        first: int,
        nest: _Nest | None = None,
        muted: bool = False,
        repeat: bool = False,
    ) -> Iterator[MemberSpan]:
        """The spans of the inner archive ``data``: its members, numbered from
        ``first`` in what it reports, and their decoded data.

        With ``nest``, each span's member is noted as that inner archive's, for the
        listing to record (``_walk_records``). ``muted`` drops what the inner reader
        reports while it reads its headers, for a reopen (``_reopen_nested``).
        ``repeat`` builds the inner reader as one that reads again what the listing's
        inner reader reported: it salvages as that one did and records none of the
        salvage codes (``SalvageRequest.repeat``)."""
        # A ``take()`` stream over a seekable source becomes a view of it
        # (``_view_of_taken``): the inner reader reads it with random access. The
        # reader does not own its source, so the view is closed here, however the
        # read ends.
        data = _view_of_taken(data)
        if isinstance(data, _TakenBytes):
            self._takes_given_inward.add(data)
        try:
            yield from self._spans_of_inner(
                backend_cls,
                data,
                fmt,
                first=first,
                nest=nest,
                muted=muted,
                repeat=repeat,
            )
            if isinstance(data, _TakenView):
                data.check_whole()
        finally:
            if isinstance(data, _TakenView):
                data.close()

    def _spans_of_inner(
        self,
        backend_cls: type[ReadBackend],
        data: BinaryIO,
        fmt: ArchiveFormat,
        *,
        first: int,
        nest: _Nest | None,
        muted: bool,
        repeat: bool,
    ) -> Iterator[MemberSpan]:
        """:meth:`_nested_spans`, once ``data`` is the stream the inner reader
        reads."""
        collector = self._diagnostics_collector
        quiet = collector.muted if muted else nullcontext
        # The decoder that gives ``data`` may not have read its header yet (an xz,
        # zstd or LZMA Alone member from ``ReaderContext.decompress``): the first
        # byte makes it declare its working set, so the inner cap counts it.
        seekable = isinstance(data, _TakenView)
        with collector.member_ids_from(first), quiet():
            head = data.read(1) or b""
            if seekable:
                data.seek(0)
        config = self._nested_config()
        # An inner archive salvages when this one was asked to, whether or not this
        # format has a salvage search of its own. The inner reader is built with
        # streaming=True because its source is the member's data, which reads forward
        # only, except over a view of a seekable source, which it reads with random
        # access. Its reads there are the outer reader's bytes, which only a decode
        # draws from the budgets: the inner reader's codec stages charge this listing,
        # and its decoders share max_decoder_memory, as over a forward stream. One
        # search (``search_forward``) reads forward, so it can run there; whether the
        # walk can go back after it, into the data of a member the search found but
        # could not confirm, is the format's call, and a format that cannot records
        # SALVAGE_UNAVAILABLE (reason "forward_only_reader"). A caller's open_archive
        # refuses ``streaming=True`` under salvage, ``parent=`` or not.
        with (
            collector.member_ids_from(first),
            reading_inside(self),
            requesting_salvage(
                self._salvage_mode.requested,
                supported=backend_cls.SUPPORTS_SALVAGE,
                repeat=repeat,
            ),
            quiet(),
        ):
            source = ArchiveSource.for_stream(
                cast(BinaryIO, PrefixedStream(head, data))
                if head and not seekable
                else data,
                # The view's length is a fact: the bytes the outer source holds.
                length=data.size if isinstance(data, _TakenView) else None,
            )
            # What reads it is the outer reader's own code: its errors are about the
            # data.
            source.reads_archiveys_own()
            reader = backend_cls().open_read(
                source,
                format=fmt,
                streaming=not seekable,
                passwords=None,
                encoding=self._encoding,
                archive_name=self._archive_name,
                config=config,
                collector=collector,
            )
        # The inner archive's reader and packages are listed in the outer reader's
        # ``backends_used``, which is the only one the caller holds.
        reader._usage.report_backends_to(self._usage)
        random_access = (
            _OpenNest(reader, data, collector, first)
            if isinstance(data, _TakenView)
            else None
        )
        try:
            pairs = iter(reader.stream_members())
            place = 0
            while True:
                with collector.member_ids_from(first), quiet():
                    pair = next(pairs, None)
                if pair is None:
                    return
                member, stream = pair
                outer = _outer_copy(member)
                if nest is not None:
                    self._nest_spans[id(outer)] = (outer, nest, place)
                place += 1
                yield MemberSpan(
                    outer,
                    data=None
                    if stream is None
                    else _NestedData(
                        cast(BinaryIO, stream),
                        collector,
                        first,
                        member,
                        outer,
                        nest=random_access,
                    ),
                )
        finally:
            with collector.member_ids_from(first), quiet():
                reader.close()

    def _nested_config(self) -> ArchiveyConfig:
        """The configuration of a reader inside this one: this one's, with
        ``max_decoder_memory`` less the largest working set a decoder of this archive
        has declared so far (``_nested_spans`` reads the inner archive's first byte
        first, so the decoder that gives it has declared too).

        The decoders of a nest's levels run at once: an inner archive's bytes come
        out of the outer archive's decoder while the inner one decodes them. So the
        levels share one ``max_decoder_memory`` (maintainer ruling, 2026-11-08:
        "charge across the nesting"), and each level counts as one decoder holding
        the largest working set it declared before the inner reader was built. That
        counts a decoder that has ended too, which can only refuse more, never less.
        Within one level the cap stays one decoder's, as it is for an archive that
        is not nested. The inner reader's codecs, those that hand the cap to their
        library (xz, LZMA Alone, zstd) too, see what is left.
        """
        config = self._config
        limits = config.decoder_limits
        cap = limits.max_decoder_memory
        held = self._usage.snapshot().decoder_memory
        if cap is None or not held:
            return config
        return replace(
            config,
            decoder_limits=replace(limits, max_decoder_memory=max(cap - held, 0)),
        )

    def _link_target_unavailable(
        self,
        member: ArchiveMember,
        reason: str,
        message: str,
        target_in_archive: bool,
    ) -> None:
        """``ReaderContext.link_target_unavailable``: clear the member's link target
        and report why, held like any report until the member is named."""
        member.link_target = None

        def send(member_id: int | None) -> None:
            self._reports.link_target_unavailable(
                member,
                reason=reason,
                message=message,
                target_in_archive=target_in_archive,
                member_id=member_id,
            )

        if not self._hold_report(member, send):
            send(self._member_id(member))

    def _plugin_error(self, message: str) -> PluginError:
        """A :class:`PluginError` that names this reader's plugin. A helper that has no
        adapter raises it unnamed, and :meth:`_translate_exception` names it."""
        error = PluginError(message)
        self._name_plugin(error)
        return error

    def _plugin_iter(self, items: object, method: str) -> Iterator[Any]:
        """What the reader's ``method`` returned, as an iterator. Checked here: the
        ``TypeError`` of ``iter()`` would go to the plugin's translator."""
        if not isinstance(items, Iterable):
            raise self._plugin_error(
                f"{type(self._reader).__name__}.{method}() must return an iterable, not "
                + type(items).__name__
            )
        return iter(items)

    def _checked_verdict(self, value: object) -> PasswordConfirmVerdict | None:
        """``value`` as a ``MemberData``/``MemberRecord``/``MemberSpan.unlocked``, or a
        plugin bug."""
        if value is None or (
            isinstance(value, PasswordConfirmVerdict)
            and value is not PasswordConfirmVerdict.REJECTED
        ):
            return value
        raise self._plugin_error(
            f"{type(self._reader).__name__} gave unlocked={value!r}, not CONFIRMED, "
            "INCONCLUSIVE or None"
        )

    def _name_plugin(self, error: PluginError) -> None:
        provider = get_registry().provider_of(self._plugin.format.container)
        name_plugin_error(error, self._plugin, provider)

    @override
    def _translate_exception(self, exc: Exception) -> ArchiveyError | None:
        # A plugin that broke the interface is a plugin bug, not a fault in the
        # archive: not offered to the plugin's translator, which may map every
        # ValueError to corruption. Every interface check raises ``PluginError``,
        # wherever it runs, and is named here. An over-read may be one too (a stream
        # returned more than ``read(n)`` asked for); the shared error boundaries
        # already raise it as itself (``OverReadError``), and this arm keeps it from
        # the plugin's translator on any other path.
        if isinstance(exc, PluginError):
            self._name_plugin(exc)
            return None
        if isinstance(exc, (ArchiveyUsageError, OverReadError)):
            return None
        translated = (
            self._reader.translate_exception(exc) if self._reader_open else None
        )
        if translated is None:
            translated = self._plugin.translate_exception(exc)
        _note_translated(exc, translated)
        return translated

    def _member_digests(
        self, member: ArchiveMember, digests: tuple[MemberDigest, ...], method: str
    ) -> tuple[dict[HashAlgorithm, bytes], CustomDigests]:
        """The digests to check: the member's listed ``hashes`` and ``digests``, which
        the plugin's ``method`` returned with the member's data.

        A digest archivey computes itself joins the listed ones, and is published on
        ``member.hashes`` as a built-in format publishes a CRC-32 it reads from a local
        header. When the listing already holds that name with another value, the
        archive stores two values for one checksum (an index and a local header that
        disagree): both are checked, so a read that reaches the end raises for
        whichever does not match, instead of one silently replacing the other. Any
        other digest is computed with the plugin's hasher.
        """
        expected = dict(member.hashes)
        listed = {str(key).lower(): (key, value) for key, value in expected.items()}
        custom: dict[str, tuple[bytes, Callable[[], Hasher]]] = {}
        published: dict[HashAlgorithm, bytes] = {}
        seen: set[str] = set()
        for digest in digests:
            key = digest.name.lower()
            if key in seen:
                self._refuse_digest(
                    digest, method, "which another digest of the member uses"
                )
            seen.add(key)
            algorithm = _ALGORITHMS.get(key)
            if algorithm is not None:
                # Every HashAlgorithm has a hasher of archivey's own (CRC-32, BLAKE2sp).
                built_in = hasher_factory(algorithm)
                assert built_in is not None
                factory = built_in
            elif digest.new is not None:
                factory = digest.new
            else:
                self._refuse_digest(
                    digest, method, "which archivey does not compute, with no hasher"
                )
            if key in listed:
                listed_key, prior = listed[key]
                if hasher_factory(key) is None:
                    # A listed name archivey has no hasher of its own for: the
                    # listed value is checked with the plugin's hasher too. One
                    # archivey can hash (hashlib's ``sha1``) keeps archivey's.
                    del expected[listed_key]
                    custom[key] = (prior, factory)
                if prior != digest.expected:
                    custom[f"{key} from {method}()"] = (digest.expected, factory)
            elif algorithm is not None:
                expected[algorithm] = published[algorithm] = digest.expected
            else:
                custom[key] = (digest.expected, factory)
        if published:
            member.hashes = {**member.hashes, **published}
        return expected, custom

    def _refuse_digest(
        self, digest: MemberDigest, method: str, reason: str
    ) -> NoReturn:
        raise self._plugin_error(
            f"{type(self._reader).__name__}.{method}() returned a digest "
            f"named {quoted(digest.name)}, {reason}"
        )

    @override
    def _get_archive_info(self) -> ArchiveInfo:
        with self._translated_errors(), self._handle_guard():
            info = self._reader.archive_info()
            if not isinstance(info, ReaderArchiveInfo):
                raise self._plugin_error(
                    f"{type(self._reader).__name__}.archive_info() must return a "
                    f"ReaderArchiveInfo, not {type(info).__name__}"
                )
        cost = self._cost(info)
        # A plugin's keys are its own, namespaced by its format (``"ace.method"``), so
        # they are not in the inventory of built-in keys and are copied in as data. A
        # built-in format-API reader's keys (``"cpio.variant"``) are in that inventory.
        extra = ArchiveInfoExtra()
        extra.update(info.extra)
        return ArchiveInfo(
            format=self._format,
            format_version=info.format_version,
            is_solid=self._is_solid(info),
            member_count=None,
            comment=info.comment,
            is_encrypted=bool(info.is_encrypted),
            is_multivolume=self._volume_count > 1,
            cost=cost,
            extra=extra,
        )

    def _cost(self, info: ReaderArchiveInfo) -> CostReceipt:
        raise NotImplementedError

    def _is_solid(self, info: ReaderArchiveInfo) -> bool:
        # One compression stream around a sequential format makes it solid, as for a
        # compressed TAR.
        return info.is_solid or self._format.stream is not StreamFormat.UNCOMPRESSED

    def _report_listed(self, member: ArchiveMember, presented: str, index: int) -> None:
        """The reports archivey makes on every member a plugin lists, whatever its
        shape: a name normalization, and a directory that declares data."""
        emit_member_name_normalized(
            self._diagnostics_collector,
            member=member,
            presented_name=presented,
            archive_name=self._archive_name,
            member_id=index,
        )
        # The codec the plugin set on the member (``decode_name_and_encoding``). A
        # member a nested built-in reader listed (a TAR inside a makeself or deb)
        # carries that reader's report already, or that reader's decision that none
        # applies (marked on the member, whatever the retention cap keeps: a RAR5
        # name), and a built-in reader whose raw_name can be another
        # encoding (ISO's Joliet and UDF) reports itself.
        codec = (
            None if self._plugin._reports_own_name_fallback else member.name_encoding
        )
        if codec is not None and not member._name_fallback_reported:
            self._reports.name_fallback_encoding(
                member, index, codec=codec, format_label=self._format.display_name
            )
        if member.type is MemberType.DIRECTORY and member.size:
            # No format gives a directory content: the bytes are delivered by a read and
            # dropped by extraction, as for a built-in format (data model, DR-3).
            self._reports.directory_data_ignored(member, index)

    @override
    def _close_archive(self) -> None:
        try:
            with self._idle_nest_lock:
                self._idle_nest = None
            for spans in list(self._nested_iterators):
                cast(Generator[MemberSpan, None, None], spans).close()
            with self._translated_errors(), self._handle_guard():
                self._reader.close()
        finally:
            self._reader_context._release_kernels()
            # A closed reader opens nothing again, and keeps no password it won.
            self._saved_winners.clear()
            if self._shared is not None:
                self._shared.close()


class IndexedReaderAdapter(_PluginAdapter):
    """Serves an :class:`~archivey.formats.IndexedReader` through the internal reader
    contract."""

    _RECORDS_NESTS = True

    # The archive's region inside the source, ``[_origin, _region_end)``: set only for
    # a built-in format that ships behind a self-extracting stub (``SFX_MAGIC``), from
    # detection's ``payload_offset`` and ``payload_end`` (``ReadBackend.open_read``).
    # The reader sees the region as its whole source.
    # ``stub_scan``, for a format that may sit behind a stub, is its signatures and the
    # check of a hit: a region that starts with none of them is scanned at the open.
    def __init__(
        self,
        *args: Any,
        region: tuple[int, int | None] = (0, None),
        program: ProgramResources | None = None,
        stub_scan: tuple[Sequence[ScanNeedle], HitValidator] | None = None,
        **kwargs: Any,
    ) -> None:
        self._origin, self._region_end = region
        self._stub_scan = stub_scan
        self._program = program
        super().__init__(*args, **kwargs)

    @override
    def _will_read(self, start: int, end: int) -> None:
        # The reader's offsets count from the region's start.
        super()._will_read(self._origin + start, self._origin + end)

    @override
    def _open_reader(self, context: ReaderContext) -> IndexedReader[Any]:
        source = self._source
        assert source is not None
        region: BinaryIO = source
        if self._origin or self._region_end is not None:
            end = self._region_end
            region = SlicingStream(
                source,
                start=self._origin,
                length=None if end is None else max(0, end - self._origin),
            )
        self._shared = shared = SharedSource(
            region,
            wrap_handle=self._seek_handle_wrapper(),
            refuse_reentry=refuse_reentered_read,
        )
        plugin_source = ReaderSource(
            self._marked_view, shared.size, source.path, shared.read_at
        )
        plugin_source._origin = self._origin
        plugin_source._program = self._program
        # Only a remote source acts on a hint; elsewhere a reader would gather hints
        # (the ISO reader reads a path table for them) that change nothing.
        if source.is_lone_remote:
            plugin_source._will_read = self._will_read
        plugin_source._progress_reporter = source.progress_reporter
        plugin = self._plugin
        assert isinstance(plugin, IndexedFormatHandler)
        opened: IndexedReader[Any] | None = None
        try:
            # What the open decodes (an index) is part of the first listing, as the
            # first step of a sequential walk is.
            with self._translated_errors(), self._handle_guard(), self._listing_work():
                plugin_source, scan_miss = self._past_a_stub(plugin_source)
                try:
                    reader = plugin.open(plugin_source, context)
                except CorruptionError as exc:
                    if scan_miss is None:
                        raise
                    raise scan_miss from exc
                reader = self._resolve_returned(
                    reader,
                    key=("open",),
                    run=_call,
                    allow_provider=True,
                    method=f"{type(plugin).__name__}.open()",
                )
                if not isinstance(reader, IndexedReader):
                    self._wrong_reader(reader, "open", "an IndexedReader")
                opened = reader
                self._listing_cost = self._declared_listing_cost(reader)
        except BaseException:
            # As _close_archive closes: reader, then source. A failing close() must not
            # replace the error being raised.
            try:
                if opened is not None:
                    with suppress(Exception), self._handle_guard():
                        opened.close()
            finally:
                shared.close()
            raise
        self._indexed = opened
        self._MEMBER_LIST_UPFRONT = self._listing_cost is ListingCost.INDEXED
        return opened

    def _declared_listing_cost(self, reader: IndexedReader[Any]) -> ListingCost:
        """The reader's ``listing_cost``, checked: it goes into the public receipt, and
        decides whether a peek may list the members."""
        name = type(reader).__name__
        # A reader written for archivey 0.6 may still say ``False`` here. Ignoring it
        # would report the default, ``INDEXED``, and let a peek run its whole scan.
        # Looked up without the reader's own ``__getattr__``, which may answer any name.
        if inspect.getattr_static(reader, "member_list_upfront", None) is not None:
            raise self._plugin_error(
                f"{name} sets member_list_upfront, which archivey no longer reads: "
                "set listing_cost to a ListingCost instead"
            )
        cost: object = reader.listing_cost
        if not isinstance(cost, ListingCost):
            raise self._plugin_error(
                f"{name}.listing_cost is {type(cost).__name__}, not a ListingCost"
            )
        return cost

    def _past_a_stub(
        self, source: ReaderSource
    ) -> tuple[ReaderSource, CorruptionError | None]:
        """``source`` from its archive on, for a format that may sit behind a
        self-extracting stub, found with the signatures, the check and the window
        detection uses, so a forced ``format=`` reads the archive detection would.

        Where nothing is found the reader still gets the source, since an empty archive
        may have no signature (an LHA one is a zero byte), with the error that
        explains the miss if the reader refuses it. So the reader of such a format must
        refuse bytes that do not start with its header."""
        if self._stub_scan is None:
            return source, None
        needles, validator = self._stub_scan
        reach = max(n.offset + len(n.magic) for n in needles)
        head = source.read_at(0, reach)
        if len(head) < reach or any(
            head.startswith(n.magic, n.offset) for n in needles
        ):
            return source, None
        scan = scan_reader_source(source, needles, validator)
        if scan.hit is None:
            return source, scan_miss_error(self._format.display_name, scan)
        return rebased_source(source, scan.hit.candidate_origin), None

    def _marked_view(self, start: int, length: int | None) -> BinaryIO:
        """``ReaderSource.view``: a view of the shared source, marked with its span
        for the range hint archivey gives when the view is read as a member's data."""
        shared = self._shared
        assert shared is not None
        view = shared.view(start, length)
        size = view.size
        if size:
            mark_read_span(
                view, functools.partial(self._will_read, start, start + size)
            )
        return view

    @override
    def _cost(self, info: ReaderArchiveInfo) -> CostReceipt:
        return CostReceipt(
            listing_cost=self._listing_cost,
            access_cost=AccessCost.SOLID if info.is_solid else AccessCost.DIRECT,
            stream_capability=StreamCapability.SEEKABLE,
            solid_block_count=None,
        )

    @override
    def _walk_members(self) -> Iterator[ArchiveMember]:
        # One boundary and one guard for the whole walk: both are reusable, and
        # building them per member is a measurable part of listing a large archive.
        boundary = self._translated_errors()
        guard = self._handle_guard()
        tracker = self._listing_tracker
        tracker.release_held()
        with boundary, guard:
            # A plain function (not a generator) lists, and may hold, in this call.
            self._walk_step = _LISTING
            try:
                records = self._plugin_iter(
                    self._indexed.iter_members(), "iter_members"
                )
            finally:
                self._walk_step = None
        try:
            yield from self._walk_records(records, boundary, guard)
        except BaseException:
            self._close_steps(records, guard)
            raise
        finally:
            # A span the plugin took from an inner archive and never yielded.
            self._nest_spans.clear()

    def _walk_records(
        self,
        records: Iterator[object],
        boundary: AbstractContextManager[object],
        guard: AbstractContextManager[object],
    ) -> Iterator[ArchiveMember]:
        """The members of the plugin's ``iter_members()`` steps, typed and named."""
        index = 0
        tracker = self._listing_tracker
        while True:
            self._walk_index = index
            with boundary, guard:
                record = self._walk_next(records)
            if record is _END:
                return
            if not isinstance(record, MemberRecord):
                raise self._plugin_error(
                    f"{type(self._reader).__name__}.iter_members() yielded "
                    f"{type(record).__name__}, not a MemberRecord"
                )
            member = record.member
            if not isinstance(member, ArchiveMember):
                raise self._plugin_error(
                    f"{type(self._reader).__name__}.iter_members() yielded "
                    f"{type(member).__name__}, not an ArchiveMember"
                )
            self._refuse_listed_twice(member, index)
            if (
                self._checked_verdict(record.unlocked)
                is PasswordConfirmVerdict.CONFIRMED
                and member.is_encrypted
            ):
                # The listing unlocked the member's data with a confirmed password.
                member._verified = max(member._verified, Verification.UNLOCKED)
            # A held member is counted as listed from here on, not twice.
            tracker.release_member(member)
            member._raw = record.locator
            if self._nest_spans:
                taken = self._nest_spans.pop(id(member), None)
                if taken is not None and taken[0] is member:
                    self._nest_members[index] = (taken[1], taken[2])
            self._name_member(member, index)
            index += 1
            yield member

    def _plugin_member_data(
        self,
        member: ArchiveMember,
        *,
        allow_provider: bool = True,
        winners: dict[tuple[object, ...], SavedWinner] | None = None,
        checks: _FailedChecks | None = None,
    ) -> tuple[MemberData, BinaryIO]:
        """Call the plugin's ``open_member``: its data, and its stream as archivey reads
        it, full-count and under the handle lock.

        A ``NeedsPassword`` it returns is resolved, its callbacks under the same lock
        and reopen state as ``open_member``. ``allow_provider=False`` is for a
        replacement open of a stream already unlocked (a respawn on a backward seek):
        the winner in ``winners`` (the first open's) is tried, and the provider is
        not asked."""
        member_id = member._member_id
        nest = (
            self._nest_members.get(member_id)
            if self._nest_members and member_id is not None
            else None
        )
        reopening = None if nest is None else (*nest, member)

        def run(fn: Callable[[], _T]) -> _T:
            self._reopening = reopening
            try:
                return fn()
            finally:
                self._reopening = None

        with self._translated_errors(member.name), self._handle_guard():
            data: object = run(lambda: self._indexed.open_member(member, member._raw))
            data = self._resolve_returned(
                data,
                key=("member", member_id if member_id is not None else id(member)),
                run=run,
                allow_provider=allow_provider,
                method=f"{type(self._reader).__name__}.open_member()",
                winners=winners,
            )
        if not isinstance(data, MemberData):
            raise self._plugin_error(
                f"{type(self._reader).__name__}.open_member() returned "
                f"{type(data).__name__}, not MemberData"
            )
        if data.ranges:
            self._hint_ranges(data)
        else:
            # A view, or a decoder over one, says its span itself.
            hint = read_span_hint(data.stream)
            if hint is not None:
                hint()
        stream = cast(BinaryIO, data.stream)
        if not data.bounded and _bounded(stream, member.size):
            data = data._replace(bounded=True)
        stream = _full_count(stream, checks)
        if self._handle_lock is not None:
            stream = LockedStream(stream, self._handle_lock)
        return data, stream

    def _hint_ranges(self, data: MemberData) -> None:
        """Pass ``MemberData.ranges`` to the source, as the planner's hints. The first
        ``MAX_PENDING_HINTS`` are kept: the planner holds no more at once."""
        ranges = data.ranges
        if not ranges:
            return
        if not isinstance(ranges, tuple) or not all(
            isinstance(r, tuple)
            and len(r) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in r)
            for r in ranges
        ):
            with suppress(Exception):
                data.stream.close()
            raise self._plugin_error(
                f"{type(self._reader).__name__}.open_member() returned "
                f"MemberData.ranges={ranges!r}, not a tuple of (start, end) ints"
            )
        for start, end in ranges[:MAX_PENDING_HINTS]:
            self._will_read(start, end)

    def _check_reopened(
        self, member: ArchiveMember, first: MemberData, again: MemberData
    ) -> None:
        """Refuse a replacement open whose ``MemberData`` describes its checks
        differently from the first open's: the verifier over the caller's stream was
        built from the first one's, and the replacement must deliver what it
        checks."""
        changed = [
            field
            for field, before, after in (
                # A digest's hasher factory may be a new callable each open.
                (
                    "digests",
                    _digest_values(first.digests),
                    _digest_values(again.digests),
                ),
                ("checked", bool(first.checked), bool(again.checked)),
                ("bounded", bool(first.bounded), bool(again.bounded)),
            )
            if before != after
        ]
        if changed:
            raise self._plugin_error(
                f"{type(self._reader).__name__}.open_member() gave "
                f"{quoted(member.name)} different {', '.join(changed)} when opened "
                "again: each open of a member must describe its data the same way"
            )

    @override
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        # The winners this handle's data was unlocked with: a respawn reuses them.
        winners: dict[tuple[object, ...], SavedWinner] = {}
        checks = _FailedChecks()
        data, stream = self._plugin_member_data(member, winners=winners, checks=checks)
        # Until the parts take the stream over, a raise here (a refused digest name,
        # a hasher factory that fails) leaves archivey owing it a close.
        try:
            expected, custom_digests = (
                self._member_digests(member, data.digests, "open_member")
                if data.digests
                else (member.hashes, None)
            )
            # The stream's own verdict, which a respawn replaces with its new one.
            verdict = [self._checked_verdict(data.unlocked)]
            rewind: RewindWarning | None = None
            if self._seek_declared() and not is_seekable(stream):
                # The caller asked for seekable members and the plugin's stream reads
                # forward only: a forward seek reads through, and a backward one
                # opens the member again from the start (``open_member`` once more).
                # With no listed size, a seek from the end reads through to find it.
                # The replacement takes its own verdict, and never asks the provider.
                def respawn() -> BinaryIO:
                    again, again_stream = self._plugin_member_data(
                        member, allow_provider=False, winners=winners, checks=checks
                    )
                    try:
                        verdict[0] = self._checked_verdict(again.unlocked)
                        self._check_reopened(member, data, again)
                    except BaseException:
                        again_stream.close()
                        raise
                    return again_stream

                stream = RespawnStream(
                    respawn,
                    stream,
                    size=member.size,
                    what=f"{self._format.display_name} member data",
                )
                rewind = RewindWarning(
                    codec_name=self._format.display_name, suggest_install=False
                )
            digest_error: Callable[[CorruptionError], ArchiveyError] | None = None
            # Watched whenever a verdict can apply: one stated now, an encrypted
            # member, or a respawn, which may state one the first open did not.
            if verdict[0] is not None or member.is_encrypted or rewind is not None:
                stream, digest_error = self._watch_unlocked(stream, member, verdict)
            parts = self._member_parts(
                stream,
                member.name,
                size=member.size,
                # A listed size is enforced, so a short stream raises TruncatedError
                # and a long one CorruptionError. A file listed with no size is read
                # to the end of its stream, and only its digests are checked.
                expected_size=member.size,
                expected_hashes=expected or None,
                verify_member=member,
                fill_size=member.size is None,
                checks_content=data.checked,
                bounded=data.bounded,
                custom_digests=custom_digests or None,
                rewind_warning=rewind,
                digest_error=digest_error,
            )
            parts.return_failed = checks.return_failed
            return parts
        except BaseException:
            stream.close()
            raise


_PUBLIC_MEMBER_FIELDS = tuple(
    f.name for f in fields(ArchiveMember) if not f.name.startswith("_")
)


def _outer_copy(member: ArchiveMember) -> ArchiveMember:
    """A nested reader's member as the outer listing takes it: its public fields
    and what was reported on it so far. The inner reader keeps its own object, whose
    internal state it reads again (TAR's span, at the end of its walk).

    The outer listing checks the names, once, by the names the caller sees: a copy
    the inner reader superseded under a duplicate name still takes part
    (``_superseded_by_name``)."""
    copy = ArchiveMember(
        **{
            name: getattr(member, name)
            for name in _PUBLIC_MEMBER_FIELDS
            if name != "link_target_member"
        }
    )
    copy.extra = type(member.extra)(member.extra)
    copy.hashes = dict(member.hashes)
    copy._diagnostics = member._diagnostics
    # The inner listing settled the target (an empty one it reported): the outer
    # listing does not look for it in the data, nor report it again.
    copy._link_target_resolved = member._link_target_resolved
    copy._link_target_absent = member._link_target_absent
    copy._name_fallback_reported = member._name_fallback_reported
    copy._superseded_by_name = member._superseded_by_name
    return copy


class SpanningCheck:
    """A check over the data of several members that the reader runs itself,
    such as a makeself payload's MD5, which covers every file of the TAR in it.

    The reader calls :meth:`cover` on each member the check covers before yielding
    it, and :meth:`passed` or :meth:`failed` once the check ran. Until it passes, a
    covered file's ``verifiable`` is ``CHECKSUM``, as for a ``.tar.gz`` trailer; a
    pass raises every covered file to ``CHECKSUM``, read or not, and a failure makes
    each one a failure of ``verify_all()``. A file covered with ``proves_data=False``
    is only a failure on a failure. A walk that stops before the check runs
    leaves the covered files as failures too (``_note_spanning_unreachable``).
    """

    __slots__ = ("_adapter", "_covers", "_key", "_proves")

    def __init__(self, adapter: _PluginAdapter, key: object) -> None:
        self._adapter = adapter
        self._key = key
        self._covers: list[ArchiveMember] = []
        self._proves: list[ArchiveMember] = []

    def cover(self, member: ArchiveMember, *, proves_data: bool = True) -> None:
        """Count ``member`` as covered, if it is a file: other members have no data.

        ``proves_data=False`` is for a check over bytes the member's data is decoded
        from by a key no check confirmed (an encrypted payload's digest over its
        ciphertext): a failure still makes the member a failure of ``verify_all()``,
        but a pass does not check its data, so it neither sets nor raises the
        member's level."""
        if member.is_file:
            self._covers.append(member)
            if proves_data:
                mark_spanning_checksum(member)
                self._proves.append(member)

    def passed(self) -> None:
        """The check matched: every covered file it proves is checked, except one
        whose own read failed in the ``verify_all()`` running the check
        (``ReaderContext._spanning_pass``): its bytes are not all proved."""
        self._adapter._spanning_check_ran(self._key)
        failed = self._adapter._failed_reads
        for member in self._proves:
            if id(member) not in failed:
                raise_member_level(member, Verification.CHECKSUM, Verification.CHECKSUM)

    def failed(self, message: str) -> SpanningCheckError:
        """The check did not match. Returns the error for the reader to raise; every
        later ``verify_all()`` returns each covered file with it."""
        error = SpanningCheckError(message, covers=tuple(self._covers))
        error.archive_name = self._adapter._archive_name
        # Kept until a later walk passes the check: a read of a covered member that
        # stops before the payload's end does not run it again.
        self._adapter._spanning_unreachable[self._key] = error
        return error

    def did_not_run(self, cause: BaseException | None) -> None:
        """The check could not run (``cause`` says why: a limit, a codec the policy
        refuses), so nothing proves the covered files: every later ``verify_all()``
        returns each one that has not reached ``CHECKSUM`` another way."""
        self._adapter._note_spanning_unreachable(self._key, self._covers, cause)


class _HeldInnerData(io.BytesIO):
    """Bytes of an inner archive's member (``ReaderContext.open_nested``) that a
    reader read whole and hands out again as the span's data (a ``.deb``'s
    ``control``, ``ReaderContext.read_nested``). The inner reader's decode stages
    charged them to the listing as they decoded them, so the outer walk does not
    charge them again (``_PluginAdapter._decoded_stream``)."""


def read_nested(span: MemberSpan) -> tuple[bytes, MemberSpan]:
    """``ReaderContext.read_nested``: the whole data of a span ``open_nested``
    yielded, and the span with its data served from those bytes."""
    data = span.data
    if data is None:
        return b"", span._replace(data=_HeldInnerData(b""))
    if not isinstance(data, _NestedData):
        raise PluginError(
            "ReaderContext.read_nested() takes a span with the data open_nested() "
            "gave it"
        )
    held = data.read()
    return held, span._replace(data=_HeldInnerData(held))


class _NestedData(io.RawIOBase):
    """An inner member's data (``ReaderContext.open_nested``): what the inner reader
    reports while it is read names the member as the outer listing numbers it."""

    # What close() reads, set before __init__ runs.
    _stream: BinaryIO | None = None

    def __init__(
        self,
        stream: BinaryIO,
        collector: DiagnosticCollector,
        first: int,
        inner: ArchiveMember,
        outer: ArchiveMember,
        *,
        nest: _OpenNest | None = None,
        repeat: bool = False,
    ) -> None:
        self._stream = stream
        # The listing read this archive, so what a read finds about the archive as a
        # whole (bytes after its compressed stream, say) was reported then.
        self._quiet = collector.archive_reports_muted if repeat else nullcontext
        # The inner archive, when its reader reads with random access (a view of a
        # seekable source): it can open the member again while the walk is inside it,
        # and a walk that passes the data decodes nothing for it. ``None`` when the
        # inner reader reads forward through the data.
        self.nest = nest
        self._collector = collector
        self._first = first
        # What the inner reader attaches to its member while the data is read is
        # attached to the member the caller holds too.
        self._inner = inner
        self._outer = outer
        self._seen = len(inner._diagnostics)

    def attach_to(self, member: ArchiveMember) -> None:
        """Attach what the inner reader attaches from now on to ``member`` instead:
        the listed member, for data read again (``_reopen_nested``)."""
        self._outer = member

    @property
    def inner(self) -> ArchiveMember:
        """The member as the inner reader listed it."""
        return self._inner

    def _pass_on_diagnostics(self) -> None:
        attached = self._inner._diagnostics
        if len(attached) > self._seen:
            outer = self._outer
            new = outer._diagnostics + attached[self._seen :]
            object.__setattr__(outer, "_diagnostics", new)
            self._seen = len(attached)

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Any) -> int:
        stream = self._stream
        assert stream is not None
        try:
            with self._collector.member_ids_from(self._first), self._quiet():
                data = stream.read(len(buffer))
        except CorruptionError as e:
            damage = self.nest.damage() if self.nest is not None else None
            if damage is None:
                raise
            raise damage from e
        finally:
            self._pass_on_diagnostics()
        buffer[: len(data)] = data
        return len(data)

    @override
    def close(self) -> None:
        if not self.closed:
            try:
                stream = self._stream
                if stream is not None:
                    with self._collector.member_ids_from(self._first), self._quiet():
                        stream.close()
                    self._pass_on_diagnostics()
            finally:
                super().close()


def _on_demand(data: object) -> bool:
    """Whether the outer walk moves past a span's ``data`` without draining it, as past
    a ``data_on_demand`` reader's: an inner reader gets past its own members, from a
    pipe too, also past one it cannot decode."""
    return isinstance(data, _NestedData)


class _OpenNest:
    """An inner archive a walk is inside, whose reader reads it with random access
    (``view``, over the outer archive's source)."""

    __slots__ = ("_collector", "_first", "_reader", "_view")

    def __init__(
        self,
        reader: BaseArchiveReader,
        view: _TakenView,
        collector: DiagnosticCollector,
        first: int,
    ) -> None:
        self._reader = reader
        self._view = view
        self._collector = collector
        self._first = first

    @property
    def is_open(self) -> bool:
        """Whether the walk is still inside it: its view is closed with its reader, or
        ended by a walk that moved on without reading the inner archive to its end."""
        return not (self._view.gone() or self._view.closed)

    def damage(self) -> CorruptionError | None:
        """The damage that ended the bytes the inner reader reads, when they are
        decoded ones (``WatchedTake.over``)."""
        view = self._view
        return view.damage() if isinstance(view, _TakenLayer) else None

    def open(self, inner: ArchiveMember, listed: ArchiveMember) -> _NestedData:
        """The data of ``inner``, a member the inner reader has listed, from its
        start. What that reader reports while it is read is attached to ``listed``.

        Opened as the inner reader's own pass opens it, lazily and held to the ratio,
        but beside that pass, which is suspended at a member whose stream is closed:
        a data walk serves one stream at a time."""
        reader = self._reader
        stream = reader._lazy_member_stream(inner, register=False)
        reader._apply_recovery_level(stream)
        if reader._reports_member_read(inner):
            stream = reader._reporting_stream(inner, stream)
        reader._hold_to_ratio(stream, inner, counted_as=inner)
        return _NestedData(
            cast(BinaryIO, stream),
            self._collector,
            self._first,
            inner,
            listed,
            nest=self,
            repeat=True,
        )


class _Nest:
    """An inner archive an indexed listing read (``ReaderContext.open_nested``)."""

    __slots__ = ("first",)

    def __init__(self, first: int) -> None:
        # The member id the outer listing gave its first member.
        self.first = first


def _closing_data(
    spans: Iterator[MemberSpan], data: BinaryIO | io.RawIOBase
) -> Iterator[MemberSpan]:
    """``spans``, closing ``data`` once they end or are closed."""
    try:
        yield from spans
    finally:
        try:
            cast(Generator[MemberSpan, None, None], spans).close()
        finally:
            data.close()


class _NestWalk:
    """An inner archive read again to reach a member (``_reopen_nested``): its spans,
    and the place of the next one."""

    __slots__ = ("nest", "next_index", "spans")

    def __init__(self, nest: _Nest, spans: Iterator[MemberSpan]) -> None:
        self.nest = nest
        self.spans = spans
        self.next_index = 0

    def close(self) -> None:
        cast(Generator[MemberSpan, None, None], self.spans).close()


class _Walk:
    """One walk of the archive: the layer it reads now (the archive's, or the last
    stream it decompressed), and, in random access, the buffered views it opened, one
    per layer. The listing walk is one; a walk started to reach a member's decoded
    data again (``_DataWalk``) is another, with views of its own. Each keeps the
    winners of the password requests it resolved (``winners``)."""

    __slots__ = ("layer", "salvages", "views", "winners")

    def __init__(self) -> None:
        self.layer: _Layer | None = None
        self.views: list[BinaryIO] = []
        # The salvage search of each layer (``salvage.walk_salvage``).
        self.salvages: list[WalkSalvage] = []
        # The password that won each request this walk resolved, by request key:
        # the walk's data so far was unlocked with these.
        self.winners: dict[tuple[object, ...], SavedWinner] = {}

    def close(self) -> None:
        # A closed walk keeps no password it won.
        self.winners.clear()
        views, self.views = self.views, []
        for view in reversed(views):
            view.close()


class _Layer:
    """One stream a walk reads: the archive's bytes, or the decoded bytes of a
    compression stream the walk started with ``ForwardStream.decompress``.

    ``forward`` is the walk's stream over it. ``stream`` is what ``forward`` reads: the
    streaming buffer, or a random-access walk's own view. ``shared`` (random access
    only) gives member data views of it, at the offsets ``forward`` counts.
    ``drawn`` says a decode stage under ``stream`` draws every byte it decodes from
    the config's budget, skipped members' bytes too, so its members draw nothing more.
    ``codecs`` holds the codec stream of each ``decompress()`` layer its bytes come
    through, outermost first (none for the archive's own bytes).
    """

    __slots__ = ("codecs", "drawn", "forward", "shared", "stream")

    def __init__(
        self,
        stream: ReadAheadStream,
        shared: SharedSource | None,
        *,
        drawn: bool,
        codecs: tuple[BinaryIO, ...] = (),
    ) -> None:
        self.stream = stream
        self.shared = shared
        self.drawn = drawn
        self.codecs = codecs
        self.forward: ForwardStream


class _Span:
    """Where a sequential member's data is, on its ``_raw``: ``length`` bytes from
    ``offset`` of its layer's stream, with the digests its header stored; or, for a
    member the reader decodes itself (``MemberSpan.data``), that stream (``decoded``)."""

    __slots__ = (
        "custom",
        "declared_size",
        "decoded",
        "expected",
        "layer",
        "length",
        "offset",
        "unlocked",
    )

    def __init__(
        self,
        layer: _Layer,
        offset: int,
        length: int,
        declared_size: int | None,
    ) -> None:
        self.layer = layer
        self.offset = offset
        self.length = length
        # The size the reader gave the member
        # (``SequentialReaderAdapter._declared_size``).
        self.declared_size = declared_size
        self.expected: Mapping[HashAlgorithm, bytes] | None = None
        self.custom: CustomDigests | None = None
        self.decoded: _Decoded | None = None
        # The span's ``MemberSpan.unlocked``: how sure the password that unlocked
        # this member's data is, or ``None`` for data not encrypted.
        self.unlocked: PasswordConfirmVerdict | None = None


def _named(details: DiagnosticContext, name: str) -> DiagnosticContext:
    """``details`` naming its member ``name``, when it names a member."""
    if getattr(details, "member_name", None) is None:
        return details
    return _with_fields(details, {"member_name": name})


def _with_fields(
    details: DiagnosticContext, fields: Mapping[str, object]
) -> DiagnosticContext:
    """``details`` with ``fields`` replaced: only fields the caller checked
    ``details`` has. ``DiagnosticContext`` is the base of dataclasses and no dataclass
    itself, so ``replace`` is called on it as ``Any``."""
    if not fields:
        return details
    return cast(DiagnosticContext, replace(cast(Any, details), **fields))


def _listed_name(span: MemberSpan) -> str:
    """The name archivey lists a span's member by: the same in the listing walk
    (``_name_member``) and in every walk started over."""
    member = span.member
    return normalize_member_name(member.name, member.type, backslash_is_separator=False)


def _wrapped(stream: object) -> object | None:
    """The stream that one of the wrappers archivey gives a plugin reads, or that an
    inner member's data reads, or ``None``."""
    if isinstance(stream, WrapperStream):
        return getattr(stream, "inner", None)
    if isinstance(stream, PrefixedStream):
        return stream._data
    if isinstance(stream, DelegatingStream):
        return stream._inner
    if isinstance(stream, _NestedData):
        return stream._stream
    return None


class _FailedChecks:
    """What the streams of one member's data do with bytes that failed the reader's own
    check: withhold them, or, once :meth:`return_failed` is called
    (``MemberStreamParts.return_failed``), return them and raise on the next read. A
    respawn's new stream is told too."""

    __slots__ = ("_returned", "_streams")

    def __init__(self) -> None:
        self._returned = False
        self._streams: tuple[object, ...] = ()

    def watch(self, *streams: object) -> None:
        """Tell ``streams``, which replace the ones watched before, from now on."""
        self._streams = streams
        if self._returned:
            self.return_failed()

    def return_failed(self) -> None:
        self._returned = True
        for outer in self._streams:
            stream: object = outer
            while stream is not None:
                # Optional on a plugin's stream (docs/adding-a-format.md).
                tell = getattr(stream, "return_failed_chunks", None)
                if tell is not None:
                    tell()
                stream = _wrapped(stream)


def _full_count(
    data: BinaryIO | io.RawIOBase, checks: _FailedChecks | None = None
) -> BinaryIO:
    """``data`` as archivey reads a reader's stream: full-count. ``checks`` is told of
    the streams, when they give a member's data."""
    stream = cast(BinaryIO, data)
    full = stream
    if not _reads_full(stream):
        full = FullCountStream(stream, holds=_may_wait, drops=is_failed_check)
    if checks is not None:
        checks.watch(*((stream,) if full is stream else (stream, full)))
    return full


def _may_wait(exc: Exception) -> bool:
    """Whether ``exc``, from a reader's stream, may wait behind the bytes read before
    it: every error except one from the caller's own source or callback, a stream with
    nothing ready, and a stream that cannot go on after an interrupt. The caller is told
    of those at once."""
    return not (
        isinstance(exc, (BlockingIOError, ArchiveyUsageError))
        or from_source_read(exc)
        or from_callers_source(exc)
    )


# On an exception of a plugin's library: the ``_Decoded`` whose read raised it.
_READ_FROM = "_archivey_read_from"


def _note_translated(exc: Exception, translated: ArchiveyError | None) -> None:
    """Tell the data whose read raised ``exc`` what the plugin made of it. The note is
    taken off, so the caller finds no attribute of archivey's on the plugin's
    exception, and no later translation of it sees the note again."""
    decoded = take_note(exc, _READ_FROM)
    if (
        isinstance(decoded, _Decoded)
        and translated is not None
        and decoded.failed_own_check(translated)
    ):
        decoded.check_failed = True


class _Decoded:
    """A member's decoded data as the reader handed it over (``MemberSpan.data``):
    good until the walk that yielded it moves on, when :meth:`finish` reads what is
    left of it and closes it. ``index`` is the member's place in the walk, where a
    walk started over finds it again; ``size`` (the one the reader declared) and
    ``name`` are the member's, for the drain."""

    __slots__ = (
        "check_failed",
        "checked",
        "consumed",
        "digests",
        "done",
        "failed_checks",
        "index",
        "name",
        "on_demand",
        "opens_again",
        "prefix",
        "size",
        "stream",
        "unlocked",
    )

    def __init__(
        self,
        stream: BinaryIO,
        checked: bool,
        index: int,
        size: int | None,
        name: str,
        unlocked: PasswordConfirmVerdict | None = None,
        digests: tuple[MemberDigest, ...] = (),
        *,
        on_demand: bool = False,
    ) -> None:
        self.stream = stream
        # The walk moves past the data undrained (``_on_demand``).
        self.on_demand = on_demand
        # The member is in an inner archive whose reader has random access
        # (``_OpenNest``): a seek back opens it again there.
        self.opens_again = False
        self.checked = checked
        # A read raised that check's failure, so the reader's library is past the
        # data: it is not read again.
        self.check_failed = False
        # The span's digests as (name, expected): a rewalk must state the same ones.
        self.digests = _digest_values(digests)
        # The span's ``MemberSpan.unlocked``, from the walk that yielded this data.
        self.unlocked = unlocked
        self.index = index
        self.size = size
        self.name = name
        # Bytes read so far, by the caller or the drain.
        self.consumed = 0
        # The decoded bytes of the members before it in the listing walk: what a walk
        # started over decodes to reach it.
        self.prefix = 0
        self.done = False
        # Of ``stream``, for the handle that reads it in place.
        self.failed_checks: _FailedChecks | None = None

    def read(self, n: int = -1, /) -> bytes:
        if self.done:
            raise ArchiveyUsageError(
                "member data is no longer readable: the pass has moved on"
            )
        try:
            data = self.stream.read(n)
        except Exception as exc:
            if self.checked:
                self._note(exc)
            raise
        self.consumed += len(data)
        return data

    def _note(self, exc: Exception) -> None:
        """Remember ``exc``, from a read, when it is the announced check's failure.
        Only the plugin's translator can tell for an exception of its library, and it
        runs without the reader's lock, which this read may hold: the exception carries
        this data to the boundary that translates it (:func:`_note_translated`)."""
        if isinstance(exc, ArchiveyError):
            self.check_failed = self.check_failed or self.failed_own_check(exc)
        elif not (
            isinstance(exc, OverReadError)
            or from_source_read(exc)
            or from_source_callback(exc)
        ):
            # The rest never reach the translator.
            put_note(exc, _READ_FROM, self)

    def finish(self) -> None:
        """Read what the caller left, so the reader's library is past it, and close
        the stream. A declared ``size`` caps the read at one byte past it: data longer
        than that raises ``CorruptionError``. Nothing is read after a failed check
        (:meth:`failed_own_check`)."""
        if self.done:
            return
        size = self.size
        try:
            while not self.check_failed:
                want = _SKIP_BY_READING
                if size is not None:
                    want = min(want, size + 1 - self.consumed)
                    if want <= 0:
                        break
                if not self.read(want):
                    break
            if size is not None and self.consumed > size:
                raise CorruptionError(
                    f"the decoded data of {quoted(self.name)} is longer than its "
                    f"declared size of {size} bytes"
                )
        finally:
            self.close()

    def failed_own_check(self, exc: ArchiveyError) -> bool:
        """Whether ``exc``, from a read of this data and already translated, is the
        check that ``MemberSpan.checked`` announced.

        It is this member's damage alone, as a failed digest is: it comes at the
        data's end, so the reader's library is past the data and the walk goes on.
        Whoever reads the member gets the error. ``consumed`` cannot confirm that it is
        past: a library may raise in place of the last bytes, which it has read and
        refused."""
        return self.checked and is_failed_check(exc) and not from_source_callback(exc)

    def close(self) -> None:
        self.done = True
        self.stream.close()


# A forward skip up to this many bytes reads them through the walk's buffer; a longer
# one seeks, when the stream can.
_SKIP_BY_READING = 64 * 1024
# The walk's read buffer: headers are small reads.
_WALK_BUFFER = 64 * 1024


class _BlockingReads:
    """A ``read`` that refuses a non-blocking stream's ``None`` (``read_blocking``),
    as the inner of ``read_within_reach``."""

    __slots__ = ("read",)

    def __init__(self, read: Callable[[int], bytes]) -> None:
        self.read = read


# What one read of header bytes may ask the walk's stream for at a time. A header read
# larger than this is served in steps of it, so a size field that lies costs at most
# one step more than the bytes the stream really has (``tar.parser.READ_STEP`` is the
# same size).
_HEADER_READ_STEP = 64 * 1024


class _ForwardInput(ReadOnlyIOStream):
    """A compression stream that starts part-way through a streaming walk: the rest of
    the walk's buffer, read forward. Each read takes what the buffer holds or one
    read of what has arrived, never a full count, so a codec fed from it does not wait
    on a pipe whose writer keeps it open (TAR's rule)."""

    def __init__(self, stream: BinaryIO) -> None:
        super().__init__()
        # The walk's buffer: archivey's ReadAheadStream, or a parent layer.
        self._stream = stream

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        n = check_read_size(n)
        if n == 0:
            return b""
        n = n if n > 0 else _WALK_BUFFER
        stream = self._stream
        if isinstance(stream, ReadAheadStream):
            return stream.read_arrived(n)
        return read_arrived(stream, n)


class _SpanWindow(ReadOnlyIOStream):
    """A streaming pass's member data: the next bytes of the walk's own stream, good
    while the walk is at them. The walk's stream ends early only where the archive
    does, so a read that ends before the span keeps the full-count rule (ADR 0014),
    as :class:`MemberDataView` does for a view: a sized read returns the bytes before
    the cut and the next read raises ``TruncatedError``, and a read with no size
    raises. For a member the walk sizes the span is its whole data, so no read goes
    past it and the member needs no size check of its own; a directory that lists a
    size it does not store is checked above the window (``_span_parts``). ``what``
    names the archive in the error."""

    def __init__(self, forward: ForwardStream, span: _Span, what: str) -> None:
        super().__init__()
        self._forward = forward
        self._span = span
        self._what = what
        # The bytes taken from the walk's stream, those in ``_kept`` included.
        self._done = 0
        # What a read to the end took before a later read raised: returned first.
        self._kept = KeptBytes()

    @override
    def tell(self) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        return self._done - len(self._kept.data)

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        if self.closed:
            raise ValueError("read from a closed member stream")
        n = check_read_size(n)
        if self._forward.offset != self._span.offset + self._done:
            raise ArchiveyUsageError(
                "member data is no longer readable: the pass has moved on"
            )
        if n >= 0 and not self._kept.owed:
            return self._take(n)
        # A read with no size goes on after a short read, so that an error the walk's
        # stream holds for its next read (a ratio guard's refusal, after the bytes
        # before it) comes out as itself; only a stream that has ended is a cut. The
        # bytes before a raise are kept for the retry.
        return read_keeping(self._kept, n, self._take, self._span.length)

    def _take(self, n: int) -> bytes:
        """One read of up to ``n`` bytes of the span from the walk's stream; ``b""``
        at the span's end. The stream ending before it raises the cut."""
        want = min(n, self._span.length - self._done)
        if want <= 0:
            return b""
        data = self._forward.read(want)
        self._done += len(data)
        if not data:
            raise self._cut()
        return data

    def _cut(self) -> TruncatedError:
        return TruncatedError(
            f"{self._what} is truncated inside a member's data at offset "
            f"{self._span.offset + self._done}"
        )


class _DecodedWindow(ReadOnlyIOStream):
    """A member's decoded data read through the walk that yielded it: good while the
    walk is at it, as :class:`_SpanWindow` is. Closing it leaves the data to the
    walk, which drains and closes it when it moves on."""

    def __init__(self, decoded: _Decoded) -> None:
        super().__init__()
        self._decoded = decoded
        # The bytes returned so far.
        self._done = 0
        # What a read to the end took before a later read raised: returned first.
        self._kept = KeptBytes()

    @override
    def tell(self) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        return self._done

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        if self.closed:
            raise ValueError("read from a closed member stream")
        n = check_read_size(n)
        # Checked here too: a read the kept bytes fill alone does not reach the data.
        if self._decoded.done:
            raise ArchiveyUsageError(
                "member data is no longer readable: the pass has moved on"
            )
        if n >= 0 and not self._kept.owed:
            data = self._decoded.read(n)
        else:
            data = read_keeping(self._kept, n, self._decoded.read, _SKIP_BY_READING)
        self._done += len(data)
        return data


# How many idle data walks an archive keeps (``_return_data_walk``).
_IDLE_DATA_WALKS = 2


class _DataWalk:
    """A walk started over to reach a member's decoded data again (random access):
    its views, the reader's walk, the next member's index and the data it handed out
    last, which the next step drains.

    ``nest`` is the inner archive it is inside, when that one reads with random
    access, and ``passed`` the members of it the walk has reached, by index: the walk
    opens one of them again without starting over (``reopen``)."""

    __slots__ = ("current", "nest", "next_index", "passed", "spans", "walk")

    def __init__(self, walk: _Walk, spans: Iterator[MemberSpan]) -> None:
        self.walk = walk
        self.spans = spans
        self.next_index = 0
        self.current: _Decoded | None = None
        self.nest: _OpenNest | None = None
        self.passed: dict[int, ArchiveMember] = {}

    def reached(self, index: int, data: object) -> None:
        """The walk is at the member ``index``, and its span carries ``data``. Data
        that is not an inner archive's own stream (the reader replaced it) is not
        noted, so only another walk reaches it again."""
        if not isinstance(data, _NestedData) or data.nest is None:
            return
        if data.nest is not self.nest:
            self.nest = data.nest
            self.passed.clear()
        self.passed[index] = data.inner

    def can_go_back(self) -> bool:
        """Whether the walk is inside an inner archive it can open members of again."""
        return self.nest is not None and self.nest.is_open

    def reaches(self, index: int) -> bool:
        """Whether the member ``index`` is ahead of the walk, or one it passed and can
        open again."""
        return self.next_index <= index or (index in self.passed and self.can_go_back())

    def close(self) -> None:
        self.passed.clear()
        try:
            if self.current is not None:
                self.current.close()
        finally:
            try:
                close = getattr(self.spans, "close", None)
                if close is not None:
                    close()
            finally:
                self.walk.close()


class _DataWalkStream(ReadOnlyIOStream):
    """A member's decoded data reached by a walk of its own. Closing it hands the
    walk back to the adapter, so a member opened next, further on, carries on from
    here instead of walking from the start again."""

    def __init__(
        self, adapter: SequentialReaderAdapter, walk: _DataWalk, decoded: _Decoded
    ) -> None:
        # Assigned before the base __init__: close() reads them.
        self._adapter: SequentialReaderAdapter | None = adapter
        self._walk = walk
        self._window = _DecodedWindow(decoded)
        super().__init__()

    @override
    def tell(self) -> int:
        self._checkClosed()
        return self._window.tell()

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        if self.closed:
            raise ValueError("read from a closed member stream")
        return self._window.read(n)

    @override
    def close(self) -> None:
        adapter, self._adapter = self._adapter, None
        try:
            if adapter is not None:
                try:
                    self._window.close()
                finally:
                    adapter._return_data_walk(self._walk)
        finally:
            super().close()


class SequentialReaderAdapter(_PluginAdapter):
    """Serves a :class:`~archivey.formats.SequentialReader`: its walk is the member
    walk, and member data is a window of the walk's stream (a streaming pass) or a
    view of the source at the offset the walk recorded (random access)."""

    _MEMBER_LIST_UPFRONT = False

    @override
    def _open_reader(self, context: ReaderContext) -> SequentialReader:
        plugin = self._plugin
        assert isinstance(plugin, SequentialFormatHandler)
        source = self._source
        assert source is not None
        # Streaming: the buffer the walk reads through, made here, so closed here.
        self._owned_stream: ReadAheadStream | None = None
        # The listing walk: the layer it reads now and its own views (``_new_walk``).
        self._listing_walk = _Walk()
        # The layer of the member a streaming pass yielded last.
        self._forward: ForwardStream | None = None
        # The decoded data (``MemberSpan.data``) of the member the listing walk
        # yielded last, until the walk moves on.
        self._listing_decoded: _Decoded | None = None
        # Random access: idle walks started over to reach decoded data, the last used
        # last, kept so that a member opened next carries on from one
        # (``_decoded_by_walk``).
        self._data_walk_lock = threading.Lock()
        self._idle_data_walks: list[_DataWalk] = []
        # Streams ``ForwardStream.decompress`` opened, closed with the reader. Random
        # access keeps each layer's codec and views by where it starts, so a walk
        # started over reads through the ones it opened before.
        self._layer_streams: list[BinaryIO] = []
        self._layer_sources: dict[tuple[int, int, StreamFormat], SharedSource] = {}
        # Each one's codec stream, under the same key.
        self._layer_codecs: dict[tuple[int, int, StreamFormat], BinaryIO] = {}
        # What the walk decodes on the reader's behalf, held to
        # ``decoder_limits.max_ratio`` while listing too (``_ratio_guarded``): the
        # layers' decoded bytes, each layer by its number, and the members' decoded
        # data (``MemberSpan.data``), each by its place in the walk. A walk started
        # over decodes the same bytes again and adds nothing.
        self._layer_ratio_tally = ReadRatioTally()
        self._layer_count = 0
        self._decoded_ratio_tally = ReadRatioTally()
        # A compressed pair (``.cpio.gz``): the codec stream the walk and the member
        # data read, as TAR's (``_open_outer_codec_stream``). The walk sees decoded
        # bytes only.
        self._codec_stream: BinaryIO | None = None
        # Salvage over a damaged outer codec stream's segments (design §5 of
        # ``openspec/changes/archive/2026-12-23-salvage-stream-segments``): the walk's
        # layer reads the decoded stream through them (``internal.salvage_segments``).
        self._salvage_segments: SalvageSegments | None = None
        # The files whose data is in a later segment of a damaged stream, by data
        # offset: their disjoint ranges, members, and whether that segment's block
        # checks raised them (``_refresh_member_levels``).
        self._segment_starts: list[int] = []
        self._segment_ends: list[int] = []
        self._segment_members: list[ArchiveMember] = []
        self._segment_done: list[bool] = []
        self._segment_levels_lock = threading.Lock()
        self._compressed = self._format.stream is not StreamFormat.UNCOMPRESSED
        # The ``ForwardStream.decompress`` layers the listing walk decodes members
        # through (a plugin's compressed payload), in the order met, each with its
        # codec stream (``_streams_members_sit_in``).
        self._walk_layer_codecs: list[tuple[StreamFormat, BinaryIO]] = []
        # A streaming walk over a source that can seek and is not compressed: where
        # the walk's first byte is on the source (``_decompress_layer``).
        self._walk_start: int | None = None
        # Salvage: each random-access layer's search, by the walk stream that reads
        # it (``ReaderContext._salvage``). A streaming reader (an archive read inside
        # another one) reads forward only, and the search moves back to the header
        # it finds, so it does not salvage.
        self._walk_salvages: weakref.WeakKeyDictionary[ForwardStream, WalkSalvage] = (
            weakref.WeakKeyDictionary()
        )
        if self._salvage_mode.enabled:
            if self._streaming:
                self._salvage_mode.enabled = False
                emit_salvage_unavailable(
                    self._diagnostics_collector,
                    archive_name=self._archive_name,
                    format_name=self._format.display_name,
                    reason="forward_only_reader",
                )
            else:
                context._salvage = self._walk_salvages.get
        context._read_tail = functools.partial(self._read_tail, source)
        try:
            self._open_streams(source, member_streams=self._member_streams)
        except BaseException:
            self._release_streams()
            raise
        try:
            with (
                self._translated_errors(),
                self._handle_guard(),
                self._listing_work(),
            ):
                reader = plugin.open_sequential(context)
            if not isinstance(reader, SequentialReader):
                self._wrong_reader(reader, "open_sequential", "a SequentialReader")
            self._reader = self._sequential = reader
            self._reader_open = True
            # The first step of the walk is taken now, so a file that is not one of
            # the format's archives fails to open (DR-15b), as a TAR does.
            walk = self._new_walk()
            with (
                self._translated_errors(),
                self._handle_guard(),
                self._listing_work(),
            ):
                first = self._walk_next(walk, winners=self._listing_walk.winners)
            self._open_walk: tuple[Iterator[MemberSpan], object] | None = (
                walk,
                first,
            )
        except BaseException:
            # The reader is closed as _close_archive closes it: reader, then streams.
            # A failing close() must not replace the error being raised.
            try:
                if self._reader_open:
                    self._reader_open = False
                    with suppress(Exception), self._handle_guard():
                        self._sequential.close()
            finally:
                self._release_streams()
                if self._shared is not None:
                    self._shared.close()
            raise
        return reader

    def _read_tail(self, source: ArchiveSource, n: int) -> bytes | None:
        """What ``ReaderContext.read_tail`` calls."""
        # A size the caller claims only says that the end is cheap to find; where it is,
        # the stream says.
        known = source.size is not None or source.size_hint is not None
        if self._compressed or not known or not seeks_to_end_are_cheap(source):
            return None
        start = 0
        if self._streaming:
            # The walk's stream reads a view too, so it goes back to its own place.
            assert self._walk_start is not None
            start = self._walk_start
            view = SharedView(
                self._track_source_seeks(source), start=start, lock=nullcontext()
            )
        else:
            assert self._shared is not None
            view = self._shared.view(start)
        with view:
            view.seek(max(0, view.seek(0, io.SEEK_END) - n))
            return read_blocking(view, n)

    def _open_streams(
        self, source: ArchiveSource, *, member_streams: MemberStreams
    ) -> None:
        """Open what the walk reads: a buffer over the source (streaming) or views of
        it (random access), over the decoded bytes when the format is compressed."""
        if self._streaming:
            # The walk and the member windows read one stream, as a TAR pass does.
            self._handle_lock = self._handle_lock or HandleLock(
                self._state.closing, refuse_reentered_read
            )
        if self._compressed:
            codec = self._codec_stream = self._open_outer_codec_stream(
                source,
                self._format.stream,
                self._streaming,
                member_streams=member_streams,
            )
            if self._streaming:
                # The walk reads small headers: a buffer in front makes each one a
                # copy from memory, not a decoder call. On a source that cannot seek,
                # the codec reads what has arrived, and so does this buffer (TAR's
                # rule).
                self._owned_stream = ReadAheadStream(
                    codec, _WALK_BUFFER, fill_arrived=not source.seekable()
                )
            else:
                # Each walk buffers its own view (_new_walk), and member data is a
                # view too: a read that is not where the decoder is seeks it, which
                # decodes again from the start when it goes back (a solid archive).
                # In salvage mode, over the segments a damaged stream splits into.
                segments = self._salvage_segments = SalvageSegments.open(
                    self, source, codec, member_streams
                )
                if segments is not None and segments.stream.checked_spans is not None:
                    # Before the first member is listed (``_refresh_member_levels``).
                    segments.stream.checked_spans.watch()
                self._shared = SharedSource(
                    codec if segments is None else segments.stream,
                    refuse_reentry=refuse_reentered_read,
                )
            return
        if self._streaming:
            if source.seekable():
                self._walk_start = source.tell()
            # Its view goes back to its own place after an inner archive's reader moved
            # the source (``_layer_forward``).
            self._owned_stream = self._buffered_forward_source(source, _WALK_BUFFER)
        else:
            self._shared = SharedSource(
                source,
                wrap_handle=self._seek_handle_wrapper(),
                refuse_reentry=refuse_reentered_read,
            )

    def _new_walk(self, walk: _Walk | None = None) -> Iterator[MemberSpan]:
        """A walk from the start of the archive, over a stream of its own: the listing
        walk, or ``walk`` (random access only)."""
        if walk is None:
            # Only one listing walk runs at a time: one started over replaces the last
            # one's views, and its member's decoded data.
            decoded, self._listing_decoded = self._listing_decoded, None
            try:
                if decoded is not None:
                    decoded.close()
            finally:
                self._listing_walk.close()
            if self._listing_walk.layer is not None:
                # A listing walk started over searches again from the start; the
                # first one starts from a fresh state, and finds the later stream
                # segments again.
                self._salvage_mode.restart()
                if self._salvage_segments is not None:
                    self._salvage_segments.forget()
                    self._forget_segment_levels()
            walk = self._listing_walk = _Walk()
        if self._streaming:
            stream = self._owned_stream
            assert stream is not None
            # A compressed archive's codec stream draws from the budget
            # (``_open_outer_codec_stream``).
            layer = _Layer(stream, None, drawn=self._compressed)
            # Read forward only: the source may not start at offset 0 of its handle.
            walk.layer = self._layer_forward(walk, layer, seekable=False)
        else:
            assert self._shared is not None
            walk.layer = self._random_access_layer(
                walk,
                self._shared,
                compressed=self._compressed,
                stream_format=self._format.stream,
                layer_name=(
                    self._format.stream.name.lower()
                    if self._compressed
                    else ARCHIVE_LAYER
                ),
            )
        forward = walk.layer.forward
        with self._translated_errors(), self._handle_guard():
            # A walk() that is not a generator steps, and may hold, in this call.
            self._walk_step = _LISTING if walk is self._listing_walk else _REWALK
            try:
                # It may also yield NeedsPassword requests, which every step takes
                # through ``_walk_next`` and resolves before a span is seen.
                steps = self._plugin_iter(self._sequential.walk(forward), "walk")
                return (
                    self._ending_salvage(walk, steps)
                    if self._salvage_mode.enabled
                    else steps
                )
            finally:
                self._walk_step = None

    def _ending_salvage(self, walk: _Walk, steps: Iterator[Any]) -> Iterator[Any]:
        """``steps``, a walk's, with its salvage records finished where it ends: after
        its last member, or in the damage error it raises, which then says whether
        ``SalvageLimits.max_search_bytes`` stopped a search."""
        try:
            yield from steps
        except CorruptionError as error:
            if from_source_callback(error) or not walk.salvages:
                raise
            states = [salvage.state for salvage in walk.salvages]
            for state in states:
                state.finish()
            stopped = next((state for state in states if state.limit_reached), None)
            if stopped is None:
                raise
            raise noting_search_limit(stopped, error) from error.__cause__
        for salvage in walk.salvages:
            salvage.state.finish()

    def _random_access_layer(
        self,
        walk: _Walk,
        shared: SharedSource,
        *,
        compressed: bool,
        stream_format: StreamFormat,
        layer_name: str,
    ) -> _Layer:
        """A layer over ``shared``, which holds what ``stream_format`` decodes to, with
        a view of its own for ``walk``, named ``layer_name`` in salvage records."""
        # A plain file: a read larger than the buffer rewinds the prefetched tail and
        # returns the file's own bytes. A codec keeps the join, since rewinding it
        # would decode the tail again; and a skip reads through it, which is what a
        # seek of the decoder would do, and finds where the data ends.
        view = ReadAheadStream(
            shared.view(0, None),
            _WALK_BUFFER,
            rewind_oversize=not compressed,
            holds_errors=compressed,
        )
        walk.views.append(view)
        # A codec under ``shared`` draws from the budget: an outer one
        # (``_open_outer_codec_stream``) or a ``decompress()`` layer's.
        layer = self._layer_forward(
            walk, _Layer(view, shared, drawn=compressed), seekable=not compressed
        )
        if self._salvage_mode.enabled:
            salvage = self._layer_salvage(
                walk, layer, shared, stream_format, layer_name
            )
            self._walk_salvages[layer.forward] = salvage
            walk.salvages.append(salvage)
        return layer

    def _skip_data(self, forward: ForwardStream, n: int) -> None:
        """Move the walk past the ``n`` bytes of member data it has not read. After a
        member the salvage walk lists but cannot confirm, the walk moves back into
        that data to search on, so the skip waits for the walk's next read
        (``ForwardStream._skip_later``), which the move back drops: a decoded layer
        does not decode the data for nothing, once for each such member. Every other
        skip is made here, and a member whose data runs past the end raises here,
        as without salvage."""
        salvage = self._walk_salvages.get(forward)
        if salvage is not None and salvage.moves_back():
            forward._skip_later(n)
        else:
            forward.skip(n)

    def _layer_salvage(
        self,
        walk: _Walk,
        layer: _Layer,
        shared: SharedSource,
        stream_format: StreamFormat,
        layer_name: str,
    ) -> WalkSalvage:
        """The salvage search of one random-access layer: reads through views of
        ``shared`` of its own, and moves the walk's stream to what it finds. A walk
        started over to reach member data searches as the listing did, and records
        nothing again."""
        listing = walk is self._listing_walk
        state: SalvageState = self._salvage_mode
        if not listing:
            state = QuietSalvageState(
                requested=True,
                enabled=True,
                limits=state.limits,
                collector=self._diagnostics_collector,
                archive_name=self._archive_name,
                format_name=self._format.display_name,
                lost_start=state.lost_start,
            )
        forward = layer.forward
        stream = layer.stream

        segments = self._salvage_segments if shared is self._shared else None

        def read_full(view: BinaryIO, n: int) -> bytes:
            # On a layer split into stream segments, every byte up to ``n`` that
            # decodes: a segment's decoder may return the bytes before its damage as
            # a short read and raise on the next. A raise after some bytes gives
            # those bytes; the search's reader then meets the damage itself
            # (``WalkSalvage._search_segment``). Other layers read as before.
            data = read_blocking(view, n)
            if segments is None or not data or len(data) == n:
                return data
            out = bytearray(data)
            while len(out) < n:
                try:
                    chunk = read_blocking(view, n - len(out))
                except CorruptionError as exc:
                    # ``on_source_read``'s own error is the caller's: not damage.
                    if from_source_callback(exc):
                        raise
                    break
                if not chunk:
                    break
                out += chunk
            return bytes(out)

        def read_at(offset: int, n: int) -> bytes:
            view = shared.view(offset, None)
            try:
                return read_full(view, n)
            finally:
                view.close()

        def open_reader(
            start: int,
        ) -> tuple[Callable[[int, int], bytes], Callable[[], None]]:
            # One view for one search, read forward from where it starts.
            view = shared.view(start, None)
            at = start

            def read(offset: int, n: int) -> bytes:
                nonlocal at
                if offset != at:
                    view.seek(offset - start)
                data = read_full(view, n)
                at = offset + len(data)
                return data

            return read, view.close

        def report_found(
            member: ArchiveMember, details: SalvageScanContext, message: str
        ) -> None:
            self._report(DiagnosticCode.MEMBER_FOUND_BY_SCAN, message, details, member)

        return WalkSalvage(
            state=state,
            layer=layer_name,
            size=shared.size,
            read_at=read_at,
            open_reader=open_reader,
            seek=lambda offset: forward._move_to(offset, stream.seek),
            position=lambda: forward.offset,
            report_found=report_found if listing else None,
            format_name=self._format.display_name,
            # Only the outer codec's layer has segments; a layer the walk starts
            # with ``ForwardStream.decompress`` reads as without them.
            segments=segments,
            counts_exactly=counts_exactly(
                stream_format,
                # Only the archive's own stream, not one that the walk found inside.
                self._config.formats._codec_for(stream_format)
                if shared is self._shared
                else None,
            ),
        )

    def _layer_forward(self, walk: _Walk, layer: _Layer, *, seekable: bool) -> _Layer:
        """Give ``layer`` the walk's ``ForwardStream`` over its stream."""
        stream = layer.stream
        size = layer.shared.size if layer.shared is not None else None
        # The outer codec's layer over a damaged stream's segments, in salvage mode.
        segments = (
            self._salvage_segments
            if layer.shared is not None and layer.shared is self._shared
            else None
        )

        def skip(offset: int, n: int) -> None:
            end = offset + n
            if seekable and n > _SKIP_BY_READING and (size is None or end <= size):
                if size is not None:
                    stream.seek(end)
                    return
                # A size not known: a seek past the end would not fail, and the next
                # header would read as the end of the archive. Read the last byte
                # skipped; when it is not there, read through from ``offset`` to
                # raise at the cut.
                stream.seek(end - 1)
                if read_blocking(stream, 1):
                    return
                stream.seek(offset)
            if segments is not None and segments.stream.remembers(end):
                # The segment search decoded these bytes to look at the header there.
                stream.seek(end)
                return
            left = n
            while left:
                try:
                    chunk = read_blocking(stream, min(left, _SKIP_BY_READING))
                except CorruptionError as exc:
                    if segments is None or segments.failed(exc) is None:
                        raise
                    # Codec damage that ends a stream segment: the skip moves past
                    # it, and the walk's next read there meets the damage again,
                    # where the salvage search goes on in the next segment
                    # (``WalkSalvage.search``). A skip is not a read of the bytes.
                    stream.seek(end)
                    return
                if not chunk:
                    raise TruncatedError(
                        f"the archive ends at offset {end - left}, inside the {n} "
                        f"bytes from offset {offset}"
                    )
                left -= len(chunk)

        # Each step refuses a ``None`` read, as ``skip`` does: ``read_within_reach`` takes
        # its inner's results as bytes.
        refusing = cast(
            "ReadableStream", _BlockingReads(functools.partial(read_blocking, stream))
        )

        def read(n: int) -> bytes:
            # A walk reads header bytes a size field of the archive asked for, so the
            # read must not allocate what the field says before the stream shows it
            # has the bytes (threat model, "Allocations sized by a header field").
            # A plain file of known size clamps the read to what is left, as ``skip``
            # trusts that size: no step copies, so a large honest table (an ar ``//``
            # member) costs one buffer, not the steps and their join.
            # A member read of a pass comes here too: when a later step raises, the
            # steps before it go back in the buffer for the retry.
            remaining = size - stream.tell() if seekable and size is not None else None
            return read_within_reach(
                refusing,
                n,
                remaining=remaining,
                step=_HEADER_READ_STEP,
                give_back=stream.unread,
            )

        layer.forward = ForwardStream(
            read,
            skip,
            functools.partial(self._decompress_layer, walk, layer),
        )
        layer.forward._read1_fn = lambda n: stream.read_arrived(
            min(n, _HEADER_READ_STEP)
        )
        shared, base = layer.shared if seekable else None, 0
        if self._walk_start is not None and not layer.drawn:
            # A streaming walk over a file: its own stream is a view of the source too.
            assert self._source is not None
            shared = SharedSource(
                self._source,
                wrap_handle=self._seek_handle_wrapper(),
                refuse_reentry=refuse_reentered_read,
            )
            base = self._walk_start
            # The inner reader read those bytes: the walk does not read them again.
            layer.forward._pass_view_fn = stream.seek
        if shared is not None and not layer.drawn:
            # The archive's own bytes on a seekable source: an inner archive a
            # reader takes (``ForwardStream.take``, ``_view_of_taken``) reads a view of
            # them, so its reader can go back (maintainer ruling, 2026-11-22). In one
            # streaming pass too: a decoder that fails then gives every byte before the
            # damage, as with random access.
            def view(offset: int, n: int) -> tuple[BinaryIO, int] | None:
                size = shared.size
                if size is None:
                    return None
                left = size - base - offset
                if left < 0 or (n and not left):
                    return None
                held = min(n, left)
                return shared.view(base + offset, held), held

            layer.forward._view_fn = view
            if self._walk_start is None:
                layer.forward._seek_fn = stream.seek
        return layer

    @override
    def _streams_members_sit_in(
        self,
    ) -> Iterable[tuple[StreamFormat, BinaryIO | None]]:
        """The outer codec, then each ``decompress()`` layer of the listing walk, as a
        compressed TAR names its one stream."""
        streams: list[tuple[StreamFormat, BinaryIO | None]] = []
        if self._compressed:
            streams.append((self._format.stream, self._codec_stream))
        streams.extend(self._walk_layer_codecs)
        return streams

    def _decompress_layer(
        self,
        walk: _Walk,
        parent: _Layer,
        offset: int,
        stream_format: StreamFormat,
    ) -> ForwardStream:
        """``ForwardStream.decompress``: a layer over the decoded bytes of the
        compression stream that starts at ``offset`` of ``parent``, which becomes the
        layer ``walk`` reads."""
        stream_codec = single_file_codec(stream_format)
        codec = stream_codec.codec if stream_codec is not None else None
        if codec is None:
            raise self._plugin_error(
                f"ForwardStream.decompress() takes a compression stream format, "
                f"got {stream_format!r}"
            )
        self._refuse_codec_off_by_policy(stream_format)
        # The member decoder's config (same limits), except that the stream runs to
        # the end of the archive, as a .gz file's does: bytes after its end are
        # reported, as bytes after an archive's end are, not refused. The decoded
        # bytes are held to the ratio below (``_ratio_guarded``), since listing
        # decodes all of them.
        config = replace(
            self._decoder_config,
            refuse_input_after_end=False,
            report_trailing_data=True,
            # The container's members are read through this stream, several small
            # ones to one read: a failing call that lost its bytes would take whole
            # members with it. So it recovers them whatever the caller set.
            redecode_before_damage=True,
        )
        if self._streaming:
            # The parent is done (the ForwardStream that called this refuses reads
            # now), so the codec owns what comes after it.
            codec_input: BinaryIO
            if not parent.drawn and self._walk_start is not None:
                # The parent is the archive's own bytes on a source that can seek: the
                # codec reads a view of the source from where the stream starts, as a
                # compressed TAR's codec reads its source. A decoder that fails can
                # then decode again to the failing byte, so a read that meets the
                # damage still hands back every byte before it, as random access does.
                # The walk's buffer (``ReadAheadStream`` below) reads ahead of the
                # member it is at, so without this the read that meets the damage
                # would lose members that end before it.
                assert self._source is not None
                view = SharedSource(
                    self._source,
                    wrap_handle=self._seek_handle_wrapper(),
                    refuse_reentry=refuse_reentered_read,
                ).view(self._walk_start + offset, None)
                self._layer_streams.append(view)
                codec_input = self._wrap_compressed_input(view)
            else:
                # A pipe, or a layer inside another: the codec reads the parent's
                # buffer straight on, one read of what has arrived each time:
                # outermost, so the codec puts no full-count buffer in front of it
                # (as _codec_input does for an outer stream).
                codec_input = OneReadEachStream(
                    self._wrap_compressed_input(_ForwardInput(parent.stream))
                )
            decoded = open_codec_stream(
                codec,
                codec_input,
                config=config,
                stamp=self._stamp_error_context,
                collector=self._diagnostics_collector,
            )
            self._layer_streams.append(decoded)
            self._note_walk_layer_codec(walk, stream_format, decoded)
            layer_codec = decoded
            decoded = self._guarded_layer(self._budget_drawn(decoded, stage=True))
            assert self._source is not None
            buffered = ReadAheadStream(
                decoded, _WALK_BUFFER, fill_arrived=not self._source.seekable()
            )
            self._layer_streams.append(buffered)
            layer = self._layer_forward(
                walk, _Layer(buffered, None, drawn=True), seekable=False
            )
        else:
            assert parent.shared is not None
            # The parent's source is held for the reader's life (``self._shared``, or
            # this table), so its id cannot be reused while the key is in use.
            key = (id(parent.shared), offset, stream_format)
            shared = self._layer_sources.get(key)
            if shared is None:
                view = parent.shared.view(offset, None)
                self._layer_streams.append(view)
                decoded = open_codec_stream(
                    codec,
                    self._wrap_compressed_input(view),
                    config=config,
                    stamp=self._stamp_error_context,
                    collector=self._diagnostics_collector,
                    # Read only through views, as a compressed TAR's codec is.
                    repeat_verdict=False,
                )
                self._layer_streams.append(decoded)
                self._layer_codecs[key] = decoded
                shared = self._layer_sources[key] = SharedSource(
                    self._guarded_layer(self._budget_drawn(decoded, stage=True)),
                    refuse_reentry=refuse_reentered_read,
                )
            # A walk started over meets the layer it opened the first time.
            layer_codec = self._layer_codecs[key]
            self._note_walk_layer_codec(walk, stream_format, layer_codec)
            layer = self._random_access_layer(
                walk,
                shared,
                compressed=True,
                stream_format=stream_format,
                layer_name=stream_format.name.lower(),
            )
        layer.codecs = (*parent.codecs, layer_codec)
        walk.layer = layer
        return layer.forward

    @override
    def _stream_holds_member(
        self, codec: BinaryIO | None, member: ArchiveMember
    ) -> bool:
        """The outer codec holds every member. A ``decompress()`` layer's holds the
        members the walk read from it or from a layer inside it: one stored before
        the switch never passed through its stream."""
        if codec is self._codec_stream:
            return True
        record = member._raw
        return not isinstance(record, _Span) or any(
            codec is held for held in record.layer.codecs
        )

    def _note_walk_layer_codec(
        self, walk: _Walk, stream_format: StreamFormat, codec: BinaryIO
    ) -> None:
        """Keep the codec stream of a ``decompress()`` layer the listing walk reads
        its members through (``_streams_members_sit_in``)."""
        if walk is self._listing_walk and all(
            codec is not known for _format, known in self._walk_layer_codecs
        ):
            self._walk_layer_codecs.append((stream_format, codec))

    def _guarded_layer(self, decoded: BinaryIO) -> BinaryIO:
        """A ``decompress()`` layer's decoded stream, held to the ratio with the
        walk's other layers (a layer opened inside another adds to its count)."""
        self._layer_count += 1
        return self._ratio_guarded(decoded, self._layer_ratio_tally, self._layer_count)

    def _ratio_guarded(
        self, stream: BinaryIO, tally: ReadRatioTally, key: int
    ) -> BinaryIO:
        """``stream``, bytes the walk decodes, held to ``decoder_limits.max_ratio`` of
        the archive's size in every use, listing included, as
        ``_open_outer_codec_stream`` holds an outer compression stream. Its bytes count
        toward ``tally`` as ``key``'s."""
        limits = self._ratio_limits()
        if limits.max_ratio is None:
            return stream
        return DecodeRatioGuard(
            stream,
            limits=limits,
            static_size=self._trusted_source_size(),
            consumed=self._live_consumed(),
            tally=tally,
            key=key,
            nest=self._nest,
        )

    @override
    def _walk_members(self) -> Iterator[ArchiveMember]:
        boundary = self._translated_errors()
        guard = self._handle_guard()
        tracker = self._listing_tracker
        if self._open_walk is not None:
            walk, span = self._open_walk
            self._open_walk = None
        else:
            # The holds of a walk abandoned part-way go with it.
            tracker.release_held()
            walk = self._new_walk()
            self._walk_index = 0
            with boundary, guard:
                span = self._walk_next(walk, winners=self._listing_walk.winners)
        try:
            yield from self._walk_spans(walk, span, boundary, guard)
        except BaseException:
            self._close_steps(walk, guard)
            raise
        finally:
            # The walk decoded later segments' blocks: their checks may raise the
            # members in them, wherever the walk ended.
            self._refresh_member_levels()

    def _walk_spans(
        self,
        walk: Iterator[object],
        span: object,
        boundary: AbstractContextManager[object],
        guard: AbstractContextManager[object],
    ) -> Iterator[ArchiveMember]:
        """The members of the plugin's ``walk()`` steps, from ``span`` on."""
        index = 0
        # Decoded bytes of the members walked so far (``_Decoded.prefix``).
        prefix = 0
        while span is not _END:
            self._walk_index = index
            # The layer the walk read this span's header from: a decompress() in the
            # step that yielded it moved the walk onto a new one.
            layer = self._listing_walk.layer
            assert layer is not None
            forward = self._forward = layer.forward
            member = self._take_span(span, layer, index)
            record = member._raw
            assert isinstance(record, _Span)
            decoded = self._listing_decoded = record.decoded
            if decoded is not None:
                decoded.prefix = prefix
            try:
                yield member
            except BaseException:
                # The walk is abandoned here (the generator closed): the data the
                # reader handed over is not read on.
                if decoded is not None:
                    self._listing_decoded = None
                    with suppress(Exception), guard:
                        decoded.close()
                raise
            index += 1
            self._walk_index = index
            if decoded is not None:
                self._listing_decoded = None
                self._leave_decoded(decoded)
                data = span.data if isinstance(span, MemberSpan) else None
                passed = decoded.consumed
                if isinstance(data, _NestedData) and data.nest is None:
                    # The inner reader reads past what the caller left.
                    passed = max(passed, decoded.size or 0)
                prefix += passed
                with boundary, guard:
                    span = self._walk_next(walk, winners=self._listing_walk.winners)
                continue
            with boundary, guard:
                left = record.offset + record.length - forward.offset
                # A read through the member's window or the link target's stops at
                # the data's end, so the walk is never past it.
                assert left >= 0, (record.offset, record.length, forward.offset)
                if left:
                    self._skip_data(forward, left)
                span = self._walk_next(walk, winners=self._listing_walk.winners)
        with boundary, guard:
            self._read_codec_end()
        self._raise_members_the_codec_checked()

    def _read_codec_end(self) -> None:
        """Run the outer codec's end checks when the walk stopped at its last byte.

        A codec that read its decoded size from an index (an xz index, a zstd seek
        table, lzip trailers: random access records restart points, which reads them)
        stops a read at that size without decoding what follows the data. The walk's
        views are clamped to the same size, so they never ask past it, and the check
        after the data would not run. One read at the end decodes the rest, as a
        codec that does not know its size does on its last read. A TAR walk reaches
        the same bytes through its end-of-archive checks.
        """
        codec = self._codec_stream
        shared = self._shared
        if codec is None or shared is None:
            return
        size = shared.size
        if size is not None and codec.tell() == size:
            codec.read(1)

    @override
    def _outer_codec(self) -> BinaryIO | None:
        return self._codec_stream

    @override
    def _codec_covers(self, member: ArchiveMember) -> bool:
        """As the base says, and not in a later segment of a damaged stream. Data a
        reader decodes itself (``MemberSpan.data``) or a layer it starts with
        ``ForwardStream.decompress`` is decoded again from the codec's bytes, so it is
        left to its own reads."""
        record = member._raw
        outer = self._owned_stream if self._streaming else self._shared
        segments = self._salvage_segments
        return (
            member.is_file
            and self._member_data_is_stream_bytes(member)
            and isinstance(record, _Span)
            and (record.layer.stream if self._streaming else record.layer.shared)
            is outer
            # A later segment of a damaged stream cannot reach the stream's
            # whole-stream check (design §9 of the stream segments change).
            and (segments is None or segments.stream.segment_at(record.offset) == 1)
        )

    def _take_span(self, span: object, layer: _Layer, index: int) -> ArchiveMember:
        """The member a span describes, checked, named and placed."""
        data = span.data if isinstance(span, MemberSpan) else None
        try:
            member = self._take_span_checked(span, layer, index)
        except BaseException:
            # Archivey owns the decoded data once yielded: a refused span closes it.
            if data is not None:
                with suppress(Exception), self._handle_guard():
                    data.close()
            raise
        codec = self._codec_stream
        if (
            codec is not None
            and self._codec_covers(member)
            and ask_verification_proofs(codec).content_possible
        ):
            # A walk to the end runs the codec's checksum over this member's bytes
            # (``_raise_members_the_codec_checked``).
            mark_spanning_checksum(member)
        elif self._in_later_segment(member):
            # A later segment cannot reach the stream's whole-stream check (design
            # §9): only its own units' checks can raise the member.
            self._track_segment_level(member)
            self._refresh_member_levels()
        return member

    def _forget_segment_levels(self) -> None:
        """Drop the tracked later-segment files: a walk started over lists them
        again."""
        with self._segment_levels_lock:
            self._segment_starts = []
            self._segment_ends = []
            self._segment_members = []
            self._segment_done = []

    def _track_segment_level(self, member: ArchiveMember) -> None:
        """Keep ``member``'s data range, so its segment's block checks can raise it.

        The walk lists a segment's files in data order, and a later segment's after
        an earlier one's (a retry from a segment's first byte,
        ``WalkSalvage._rejected``, comes before any file of that segment is listed), so
        each range goes at the end, as the TAR reader's do.
        """
        segments = self._salvage_segments
        assert segments is not None
        spans = segments.stream.checked_spans
        record = member._raw
        assert isinstance(record, _Span)
        start, end = record.offset, record.offset + record.length
        with self._segment_levels_lock:
            starts, ends = self._segment_starts, self._segment_ends
            if ends and start < ends[-1]:
                # Not in offset order, which the lookup in ``_refresh_member_levels``
                # needs: the file keeps its level, as in the TAR reader.
                return
            # A check that passed before the file was listed (the walk decodes
            # ahead of the headers it parses) was taken already: test it here.
            done = spans is not None and spans.covers(start, end)
            starts.append(start)
            ends.append(end)
            self._segment_members.append(member)
            self._segment_done.append(done)
        if done:
            raise_member_level(member, Verification.CHECKSUM, Verification.CHECKSUM)

    def _in_later_segment(self, member: ArchiveMember) -> bool:
        """Whether ``member`` is a file whose data is a slice of a later segment of
        the damaged outer codec stream."""
        segments = self._salvage_segments
        record = member._raw
        return (
            segments is not None
            and member.is_file
            and self._member_data_is_stream_bytes(member)
            and isinstance(record, _Span)
            and record.layer.shared is self._shared
            and segments.stream.segment_at(record.offset) > 1
        )

    @override
    def _refresh_member_levels(self) -> None:
        """Raise to ``CHECKSUM`` each file in a later segment of a damaged stream
        whose data that segment's block checks now cover (``checked_spans``), as the
        TAR walk does.

        Only the files a newly checked range touches are looked at, so listing *n*
        files costs about *n* tests, not its square.
        """
        segments = self._salvage_segments
        if segments is None:
            return
        spans = segments.stream.checked_spans
        if spans is None:
            return
        raised = []
        with self._segment_levels_lock:
            starts, ends = self._segment_starts, self._segment_ends
            done = self._segment_done
            for start, end in spans.take_new():
                i = bisect.bisect_right(ends, start)
                while i < len(starts) and starts[i] < end:
                    if not done[i] and spans.covers(starts[i], ends[i]):
                        done[i] = True
                        raised.append(self._segment_members[i])
                    i += 1
        for member in raised:
            raise_member_level(member, Verification.CHECKSUM, Verification.CHECKSUM)

    def _take_span_checked(
        self, span: object, layer: _Layer, index: int
    ) -> ArchiveMember:
        """Check a span the plugin's walk yielded against the interface, then name
        its member and record where its data is (``member._raw``)."""
        name = type(self._reader).__name__
        if not isinstance(span, MemberSpan):
            raise self._plugin_error(
                f"{name}.walk() yielded {type(span).__name__}, not a MemberSpan"
            )
        member = span.member
        if not isinstance(member, ArchiveMember):
            raise self._plugin_error(
                f"{name}.walk() yielded {type(member).__name__}, not an ArchiveMember"
            )
        self._refuse_listed_twice(member, index)
        # A held member is counted as listed from here on, not twice.
        self._listing_tracker.release_member(member)
        length = span.data_length
        if not isinstance(length, int) or length < 0:
            raise self._plugin_error(
                f"{name}.walk() yielded {quoted(member.name)} with data_length {length!r}, "
                "not a whole number of bytes"
            )
        data = span.data
        if data is not None and length:
            raise self._plugin_error(
                f"{name}.walk() yielded {quoted(member.name)} with both data and "
                f"data_length {length}: decoded data has no stored bytes to skip"
            )
        if data is None and span.checked:
            raise self._plugin_error(
                f"{name}.walk() yielded {quoted(member.name)} with checked=True and no "
                "data: stored bytes are checked against the span's digests"
            )
        taken = layer.forward._taken
        if data is None and length and taken is not None:
            if isinstance(taken, _TakenView) or taken in self._takes_given_inward:
                # An inner reader (``open_nested``) or a decoder (``decompress``)
                # was handed these bytes, and the plugin has no call left that ends
                # the take: a view refuses its reads, and the inner reader or the
                # decoder may have stopped short of the end (a tar's end padding,
                # bytes after the inner archive's end). The walk stands at the
                # take's end, as ``take()`` promises.
                layer.forward._end_take()
            elif taken.end > layer.forward.offset:
                # The stored bytes would start inside the taken range, and the read of
                # them would end the take and move past it first.
                left = taken.end - layer.forward.offset
                raise self._plugin_error(
                    f"{name}.walk() yielded {quoted(member.name)} with data_length "
                    f"{length} while the stream of its last take() still holds {left} "
                    "bytes that the walk has not read: read or skip them first, so "
                    "that the data starts where the walk stands"
                )
        # A directory's data is its declared size too: it stays a DIRECTORY, a read
        # delivers the bytes and the listing reports them (_report_listed). Decoded
        # data has no stored length to check the size against: its size is the one
        # listed, enforced when read.
        sized = data is None and (
            member.type is MemberType.FILE
            or (member.type is MemberType.DIRECTORY and length)
        )
        if sized:
            if member.size is None:
                member.size = length
            elif member.size != length:
                raise self._plugin_error(
                    f"{name}.walk() yielded {quoted(member.name)} with size {member.size} "
                    f"and data_length {length}: a member's data is stored as it is"
                )
        forward = layer.forward
        record = _Span(layer, forward.offset, length, self._declared_size(member))
        # Set before ``_name_member`` puts the listed size over the reader's: it runs
        # the caller's callback, and after an interrupt there the next walk may get this
        # object again.
        member._raw = record
        self._name_member(member, index)
        expected: dict[HashAlgorithm, bytes] | None = None
        custom: CustomDigests | None = None
        if span.digests:
            expected, custom = self._member_digests(member, span.digests, "walk")
            # A digest the walk gave a member with no data is not listed either.
            _settle_data_fields(member)
        if custom or span.checked:
            # A checksum of the plugin's own kind, or a stream that checks itself, is
            # not in ``hashes``, so the listing says here that a read to the end checks
            # the member, as ``ReaderContext.mark_checked`` does for an indexed reader.
            member._listing_checksum = True
        unlocked = self._checked_verdict(span.unlocked)
        decoded: _Decoded | None = None
        if data is not None:
            checks = _FailedChecks()
            stream = self._decoded_stream(data, index, layer, checks)
            decoded = _Decoded(
                stream,
                span.checked,
                index,
                record.declared_size,
                member.name,
                unlocked,
                span.digests,
                on_demand=_on_demand(data),
            )
            decoded.failed_checks = checks
            decoded.opens_again = (
                isinstance(data, _NestedData) and data.nest is not None
            )
        if unlocked is PasswordConfirmVerdict.CONFIRMED and member.is_encrypted:
            # The walk unlocked the member's data with a confirmed password.
            member._verified = max(member._verified, Verification.UNLOCKED)
        record.expected = expected
        record.custom = custom or None
        record.decoded = decoded
        record.unlocked = unlocked
        if (
            member.type is MemberType.SYMLINK
            and self._sequential.link_target_in_data
            and member.link_target is None
            and not member._link_target_resolved
        ):
            self._read_link_target(member, record, index)
        return member

    def _read_link_target(
        self, member: ArchiveMember, record: _Span, index: int
    ) -> None:
        """Set a symlink's target from its data, for a format that stores it there
        (``SequentialReader.link_target_in_data``), or report it too long or damaged."""
        decoded = record.decoded
        target = b""
        damage: CorruptionError | EncryptionError | None = None
        too_long = decoded is None and record.length > MAX_LINK_TARGET_BYTES
        if not too_long:
            try:
                with self._translated_errors(member.name), self._handle_guard():
                    target = (
                        record.layer.forward.read_exact(record.length)
                        if decoded is None
                        else read_exact(decoded, MAX_LINK_TARGET_BYTES + 1)
                    )
            except (CorruptionError, EncryptionError) as exc:
                if decoded is None or not decoded.failed_own_check(exc):
                    raise
                damage = exc
        if too_long or len(target) > MAX_LINK_TARGET_BYTES:
            self._reports.link_target_too_long(member, member_id=index)
            return
        if damage is None:
            damage = self._link_target_damage(member, record, target)
        if damage is None:
            # The kernel's CPIO writer counts the target's ending NUL in its size. No
            # target ends in one, so the NULs at the end are the writer's.
            stored = target.rstrip(b"\0")
            member.link_target = self._reader_context.decode_name(stored)
            if member.size is None:
                # As for a target kept in a header: the length of the target as
                # listed (member-model.md §Data fields).
                member.size = link_target_length(member.link_target)
        elif (
            isinstance(damage, EncryptionError)
            or record.unlocked is PasswordConfirmVerdict.INCONCLUSIVE
        ):
            reason, message = locked_link_target_report(
                member, unverified_data_error(damage.raw_message)
            )
            self._reports.link_target_unavailable(
                member,
                reason=reason,
                message=message,
                target_in_archive=True,
                member_id=index,
            )
        else:
            self._report_unreadable_link_target(member, damage, member_id=index)

    def _link_target_damage(
        self, member: ArchiveMember, record: _Span, target: bytes
    ) -> CorruptionError | None:
        """What the checks of a member's data say about ``target``, a symlink's whole
        data: the span's digests, and the listed size when a reader decoded it."""
        expected = record.expected if record.expected is not None else member.hashes
        size = member.size if record.decoded is not None else None
        if not expected and not record.custom and size is None:
            return None
        parts = self._member_parts(
            io.BytesIO(target),
            member.name,
            # Counted where it was read, by the walk.
            track_output=False,
            expected_hashes=expected or None,
            expected_size=size,
            custom_digests=record.custom,
        )
        try:
            # The hasher can be the plugin's own.
            with self._handle_guard(), self._member_stream(parts) as stream:
                stream.read()
        except CorruptionError as exc:
            return exc
        return None

    @override
    def _pass_reads_through_walk(self) -> bool:
        """A random-access pass reads through the walk until it ends, so a
        compressed archive (``.cpio.gz``, or one a walk decompresses part-way) is
        decoded once for the headers and the data, not once for each."""
        return True

    @override
    def _member_data_is_stream_bytes(self, member: ArchiveMember) -> bool:
        # A span's ``data_length`` bytes are stored as they are (CPIO, ar). A member
        # the reader decodes itself (``MemberSpan.data``) is compressed on its own.
        record = member._raw
        return isinstance(record, _Span) and record.decoded is None

    @override
    def _open_member_in_walk(self, member: ArchiveMember) -> MemberStreamParts:
        record = member._raw
        assert isinstance(record, _Span), "a sequential member is missing its span"
        decoded = record.decoded
        if decoded is not None:
            with self._walk_lock:
                # The window reads the plugin's stream, so under CONCURRENT it takes
                # the handle lock as every call into the plugin does (walk steps take
                # it inside _walk_lock, in the same order).
                window = (
                    self._plugin_locked(_DecodedWindow(decoded))
                    if self._decoded_in_place(decoded)
                    else None
                )
                verdict = [record.unlocked]
                checks = decoded.failed_checks
                stream: BinaryIO
                if window is not None:
                    stream = window
                else:
                    # The walk has moved past the member: a view of its own, from the
                    # start, unlocked by its own open.
                    checks = _FailedChecks()
                    stream = self._decoded_by_walk(
                        decoded, verdict=verdict, checks=checks
                    )
            return self._decoded_parts(
                member, record, decoded, stream, verdict=verdict, checks=checks
            )
        shared = record.layer.shared
        assert shared is not None

        # Stored data: _walk_lock to decide, not _handle_guard: the window reads the
        # walk's own stream (not the plugin's, as decoded data above does), which only
        # the walk also reads. Nothing but the pass moves the walk while it runs, and
        # it is done with this stream when it steps on. The view it falls back to is
        # serialized by the SharedSource.
        with self._walk_lock:
            forward = record.layer.forward
            # The walk is at the data's start only while it is on the member's
            # layer: a decompress() in the step after it moved the walk on.
            in_place = (
                self._listing_walk.layer is not None
                and forward is self._listing_walk.layer.forward
                and forward.offset == record.offset
            )
            stream = (
                _SpanWindow(forward, record, self._archive_what)
                if in_place
                else self._span_view(record)
            )
        return self._span_parts(member, record, stream)

    @override
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        record = member._raw
        assert isinstance(record, _Span), "a sequential member is missing its span"
        stream: BinaryIO
        decoded = record.decoded
        if decoded is not None:
            rewind: RewindWarning | None = None
            # The verdict of the walk whose data the caller reads: each walk to the
            # member gives its own.
            verdict = [record.unlocked]
            checks = _FailedChecks()
            if not self._streaming:
                winners: dict[tuple[object, ...], SavedWinner] = {}
                stream = self._decoded_by_walk(
                    decoded, verdict=verdict, winners=winners, checks=checks
                )
                if self._seek_declared():
                    # The caller asked for seekable members: a forward seek reads
                    # through, and a backward one walks again to the member.
                    stream = RespawnStream(
                        # A replacement open: it never asks the provider, and
                        # unlocks with the first open's winners.
                        lambda: self._decoded_by_walk(
                            decoded,
                            allow_provider=False,
                            verdict=verdict,
                            winners=winners,
                            checks=checks,
                        ),
                        stream,
                        size=member.size,
                        what=f"{self._format.display_name} member data",
                    )
                    rewind = RewindWarning(
                        codec_name=self._format.display_name,
                        suggest_install=False,
                        # A seek back decodes the members before this one again too,
                        # except in an inner archive that opens the member again.
                        min_redecode_bytes=0 if decoded.opens_again else decoded.prefix,
                    )
            elif self._decoded_in_place(decoded):
                # No handle lock: see ``_SpanWindow`` below.
                stream = _DecodedWindow(decoded)
                checks = decoded.failed_checks
            else:
                raise ArchiveyUsageError(
                    f"the data of {quoted(member.name)} is no longer readable: the "
                    "pass has moved on"
                )
            return self._decoded_parts(
                member,
                record,
                decoded,
                stream,
                rewind,
                verdict=verdict,
                checks=checks,
            )
        if self._streaming:
            forward = self._forward
            if forward is not record.layer.forward or forward.offset != record.offset:
                raise ArchiveyUsageError(
                    f"the data of {quoted(member.name)} is no longer readable: the "
                    "pass has moved on"
                )
            # No handle lock over a streaming walk's window: a streaming reader never
            # runs with the flag, and its pass refuses to move on beside a read of its
            # current stream on another thread (``ArchiveStreamImpl._move_on``).
            stream = _SpanWindow(forward, record, self._archive_what)
        else:
            shared = record.layer.shared
            assert shared is not None
            # ``open()``: a plain view, and the listed size checked above it (a
            # MemberDataView here measured slower than the size check).
            stream = shared.view(record.offset, record.length)
            return self._span_parts(member, record, stream, check_size=True)
        return self._span_parts(member, record, stream)

    @functools.cached_property
    def _archive_what(self) -> str:
        # Built once: it is read on every member open, and the format never changes.
        return f"{self._format.display_name} archive"

    def _span_view(self, record: _Span) -> BinaryIO:
        """``record``'s data for a pass the walk has left: a view that raises
        ``TruncatedError`` at a cut (:class:`MemberDataView`), as the window it stands
        in for does."""
        shared = record.layer.shared
        assert shared is not None
        view = shared.view(record.offset, record.length)
        return MemberDataView(
            view, record.offset, record.length, what=self._archive_what
        )

    def _decoded_in_place(self, decoded: _Decoded) -> bool:
        """Whether the listing walk is at the start of ``decoded``: it is the data of
        the member the walk yielded last, and nothing has read it yet."""
        return (
            decoded is self._listing_decoded
            and not decoded.done
            and decoded.consumed == 0
            and not decoded.check_failed
        )

    def _decoded_by_walk(
        self,
        decoded: _Decoded,
        *,
        allow_provider: bool = True,
        verdict: list[PasswordConfirmVerdict | None] | None = None,
        winners: dict[tuple[object, ...], SavedWinner] | None = None,
        checks: _FailedChecks | None = None,
    ) -> BinaryIO:
        """``decoded``'s data, reached by a walk of its own (random
        access): an idle one, when it is not past the member yet or is inside the
        inner archive that holds it (``_DataWalk.reaches``), or one from the
        start of the archive. The members before it are read past, as the listing
        walk does: their decoded data drained, their stored data skipped. With
        ``allow_provider=False`` (a replacement open) a request the walk yields gets
        its saved winner only. ``verdict[0]``, when given, becomes the ``unlocked``
        this walk's span gave the data: the watch over the caller's stream reads it.

        ``winners``, when given, are the winners of the handle's data. A fresh open
        fills them with the walk's; a replacement open walks with them, and takes
        the idle walk only when it unlocked what it passed with the same ones."""
        data_walk = self._take_data_walk(
            decoded.index, None if allow_provider else winners
        )
        try:
            if data_walk is not None:
                current, data_walk.current = data_walk.current, None
                try:
                    if current is not None:
                        self._leave_decoded(current)
                except ArchiveyError:
                    # Safe to drop: the listing walk drained this member the same
                    # way and would have failed on it, so a member that raises here
                    # was never listed. This open starts over.
                    self._close_data_walk(data_walk)
                    data_walk = None
            if data_walk is None:
                walk = _Walk()
                if winners is not None and not allow_provider:
                    walk.winners.update(winners)
                data_walk = _DataWalk(walk, self._new_walk(walk))
            if data_walk.next_index > decoded.index:
                target = self._reopen_passed(data_walk, decoded, checks)
            else:
                target = self._walk_to_decoded(
                    data_walk, decoded, allow_provider=allow_provider, checks=checks
                )
                data_walk.next_index = decoded.index + 1
            data_walk.current = target
            if verdict is not None:
                verdict[0] = target.unlocked
            if winners is not None and allow_provider:
                winners.clear()
                winners.update(data_walk.walk.winners)
            return self._plugin_locked(_DataWalkStream(self, data_walk, target))
        except BaseException:
            if data_walk is not None:
                self._close_data_walk(data_walk)
            raise

    def _take_data_walk(
        self, index: int, winners: Mapping[tuple[object, ...], SavedWinner] | None
    ) -> _DataWalk | None:
        """An idle walk that reaches the member ``index``, taken off the idle ones:
        one that has it behind, inside an inner archive, before the one nearest in
        front of it. With ``winners``, only one that unlocked what it passed with the
        same passwords. ``None`` when the member needs a walk from the start."""
        with self._data_walk_lock:
            idle = [
                walk
                for walk in self._idle_data_walks
                if walk.reaches(index)
                and (
                    winners is None
                    or all(
                        winners.get(key, won) == won
                        for key, won in walk.walk.winners.items()
                    )
                )
            ]
            if idle:
                best = max(idle, key=lambda walk: walk.next_index)
                self._idle_data_walks.remove(best)
                return best
            passed = [w for w in self._idle_data_walks if not w.can_go_back()]
            for walk in passed:
                self._idle_data_walks.remove(walk)
        # Closed before the new walk opens decoders of its own.
        for walk in passed:
            self._close_data_walk(walk)
        return None

    def _reopen_passed(
        self,
        data_walk: _DataWalk,
        decoded: _Decoded,
        checks: _FailedChecks | None = None,
    ) -> _Decoded:
        """The data of ``decoded``, a member ``data_walk`` passed inside the inner
        archive it is in, opened again from there. The walk stays where it is."""
        assert data_walk.nest is not None
        data = data_walk.nest.open(
            data_walk.passed[decoded.index], self._listed[decoded.index]
        )
        return _Decoded(
            self._decoded_stream(data, decoded.index, data_walk.walk.layer, checks),
            decoded.checked,
            decoded.index,
            decoded.size,
            decoded.name,
            decoded.unlocked,
            on_demand=True,
        )

    def _walk_to_decoded(
        self,
        data_walk: _DataWalk,
        decoded: _Decoded,
        *,
        allow_provider: bool = True,
        checks: _FailedChecks | None = None,
    ) -> _Decoded:
        """Step ``data_walk`` to the member ``decoded`` describes and return its data
        as this walk's reader hands it over."""
        walk = data_walk.walk
        # A step reads a header no member is named by yet, as the listing walk's do.
        boundary = self._translated_errors()
        guard = self._handle_guard()
        index = data_walk.next_index
        while True:
            with boundary, guard:
                span = self._walk_next(
                    data_walk.spans,
                    _REWALK,
                    allow_provider=allow_provider,
                    winners=walk.winners,
                )
            if span is _END:
                raise CorruptionError(
                    f"walking the archive again ended before {quoted(decoded.name)}"
                )
            if not isinstance(span, MemberSpan):
                raise self._plugin_error(
                    f"{type(self._reader).__name__}.walk() yielded "
                    f"{type(span).__name__}, not a MemberSpan"
                )
            if not isinstance(span.member, ArchiveMember):
                raise self._plugin_error(
                    f"{type(self._reader).__name__}.walk() yielded "
                    f"{type(span.member).__name__}, not an ArchiveMember"
                )
            data = span.data
            if index == decoded.index:
                try:
                    self._check_rewalked(span, decoded)
                    if data is None:
                        raise CorruptionError(
                            f"walking the archive again found no decoded data for "
                            f"{quoted(decoded.name)}"
                        )
                except BaseException:
                    if data is not None:
                        with suppress(Exception), guard:
                            data.close()
                    raise
                data_walk.reached(index, data)
                return _Decoded(
                    self._decoded_stream(data, index, walk.layer, checks),
                    span.checked,
                    index,
                    decoded.size,
                    decoded.name,
                    self._checked_verdict(span.unlocked),
                    span.digests,
                    on_demand=_on_demand(data),
                )
            # A member on the way, read past under the name it is listed by.
            name = _listed_name(span)
            if self._matches_listing(span, index):
                data_walk.reached(index, data)
            if data is not None:
                with self._translated_errors(name), guard:
                    passed = _Decoded(
                        self._decoded_stream(data, index, walk.layer),
                        span.checked,
                        index,
                        self._declared_size(span.member),
                        name,
                        on_demand=_on_demand(data),
                    )
                self._leave_decoded(passed)
            elif span.data_length:
                with self._translated_errors(name), guard:
                    layer = walk.layer
                    assert layer is not None
                    self._skip_data(layer.forward, span.data_length)
            index += 1

    def _declared_size(self, member: ArchiveMember) -> int | None:
        """The size the reader gave ``member``, which its decoded data is held to when
        the walk moves past it. Archivey lists some members with a size that does not
        describe that data (0 for a hard link, ``_settle_data_fields``), and a reader
        may yield the same object in every walk: one that a walk of this archive took
        before has the reader's size in its record. It has no archive id yet when that
        walk stopped before it was registered."""
        record = member._raw
        if isinstance(record, _Span) and member._archive_id in (None, self._archive_id):
            return record.declared_size
        return member.size

    def _matches_listing(self, span: MemberSpan, index: int) -> bool:
        """Whether a walk started over describes the member ``index`` as the listing
        did. One that does not is left to a walk of its own, which refuses it
        (``_check_rewalked``)."""
        if index >= len(self._listed):
            return False
        record = self._listed[index]._raw
        if not isinstance(record, _Span) or record.decoded is None:
            return False
        try:
            self._check_rewalked(span, record.decoded)
        except PluginError:
            return False
        return True

    def _leave_decoded(self, decoded: _Decoded) -> None:
        """The walk moves past ``decoded``: read what the caller left of it, so the
        reader's library is past it, and close it. A reader whose data reads the
        archive only when read (``SequentialReader.data_on_demand``) is not drained:
        the stream is closed, and nothing it would have decoded is decoded.

        A failed check that the member's data announced does not stop the walk
        (:meth:`_Decoded.failed_own_check`)."""
        try:
            with self._translated_errors(decoded.name), self._handle_guard():
                if self._sequential.data_on_demand or decoded.on_demand:
                    decoded.close()
                else:
                    decoded.finish()
        except ArchiveyError as exc:
            if not decoded.failed_own_check(exc):
                raise

    def _decoded_stream(
        self,
        data: BinaryIO | io.RawIOBase,
        index: int,
        layer: _Layer | None,
        checks: _FailedChecks | None = None,
    ) -> BinaryIO:
        """A reader's decoded data as archivey reads it: full-count, counted as
        decompressed output, the drain's bytes too (``_decoded_parts`` does not count
        them again), and held to the ratio, the drain too, as the data of the member
        at ``index`` of the walk.

        It draws from the nest account, except for a ``data_on_demand`` reader over a layer
        that draws already (``decompress()``): its data is a window of that layer's
        bytes, drawn there, so each byte is drawn once, as a span's is. An inner
        archive's member data (``open_nested``) does not draw the listing's
        ``max_decoded_bytes``: the inner reader's decode stages charge this listing as
        they decode it, so each byte counts there once."""
        drawn = (
            layer is not None
            and layer.drawn
            and getattr(self._reader, "data_on_demand", False)
        )
        return self._ratio_guarded(
            self._track_decompressed(
                _full_count(data, checks),
                draw_budget=not drawn,
                listing=not isinstance(data, (_NestedData, _HeldInnerData)),
            ),
            self._decoded_ratio_tally,
            index,
        )

    def _check_rewalked(self, span: MemberSpan, decoded: _Decoded) -> None:
        """Refuse a walk started over that does not yield, at the member's place, the
        member the listing walk did, described the same way (its ``checked`` and its
        digests): ``walk()`` must repeat itself, and the verifier over the caller's
        stream was built from the listing walk's word."""
        found = _listed_name(span)
        if found != decoded.name:
            raise self._plugin_error(
                f"{type(self._reader).__name__}.walk() yielded {quoted(found)} as member "
                f"{decoded.index} when walked again, not {quoted(decoded.name)}: a walk must "
                "yield the same members in the same order each time"
            )
        if _digest_values(span.digests) != decoded.digests:
            raise self._plugin_error(
                f"{type(self._reader).__name__}.walk() yielded {quoted(found)} with "
                "different digests when walked again: a walk must describe each "
                "member's data the same way each time"
            )
        if bool(span.checked) != decoded.checked:
            # The verifier over the caller's stream was built from the first walk's
            # word, and a replacement must deliver what it checks.
            raise self._plugin_error(
                f"{type(self._reader).__name__}.walk() yielded {quoted(found)} with "
                f"checked={span.checked!r} when walked again, not "
                f"{decoded.checked!r}: a walk must describe each member's data the "
                "same way each time"
            )

    def _plugin_locked(self, stream: BinaryIO) -> BinaryIO:
        """``stream``, which reads the plugin's, under the handle lock when one is
        set (CONCURRENT)."""
        if self._handle_lock is None:
            return stream
        return LockedStream(stream, self._handle_lock)

    def _return_data_walk(self, data_walk: _DataWalk) -> None:
        """Keep ``data_walk``, whose stream closed, for the next open. Called from
        that stream's close, which holds the handle lock when one is set
        (``_plugin_locked``).

        A walk inside an inner archive with random access is kept beside one more,
        since it reaches members in front of it and behind it: an open in another
        inner archive (a ``.deb``'s other tar) must not drop what it can go back to.
        Any other walk is only good for what is ahead, so the last one replaces it."""
        dropped: list[_DataWalk] = []
        with self._data_walk_lock:
            if self._reader_open:
                kept = []
                for walk in self._idle_data_walks:
                    (kept if walk.can_go_back() else dropped).append(walk)
                kept.append(data_walk)
                while len(kept) > _IDLE_DATA_WALKS:
                    dropped.append(kept.pop(0))
                self._idle_data_walks = kept
            else:
                dropped.append(data_walk)
        for walk in dropped:
            self._close_data_walk(walk, guard=False)

    def _close_data_walk(self, data_walk: _DataWalk, *, guard: bool = True) -> None:
        """Close ``data_walk``; ``guard=False`` when the caller holds the handle lock
        (the reader's close)."""
        with suppress(Exception), self._handle_guard() if guard else nullcontext():
            data_walk.close()

    def _decoded_parts(
        self,
        member: ArchiveMember,
        record: _Span,
        decoded: _Decoded,
        stream: BinaryIO,
        rewind: RewindWarning | None = None,
        *,
        verdict: list[PasswordConfirmVerdict | None] | None = None,
        checks: _FailedChecks | None = None,
    ) -> MemberStreamParts:
        """``member``'s parts over ``stream``, its decoded data. ``verdict`` is the
        cell the walks to the member fill with their span's ``unlocked``, and ``checks``
        is told of the streams under ``stream``."""
        expected = record.expected if record.expected is not None else member.hashes
        if verdict is None:
            verdict = [record.unlocked]
        digest_error: Callable[[CorruptionError], ArchiveyError] | None = None
        # Watched whenever a verdict can apply: one stated by a walk so far, an
        # encrypted member, or a respawn, whose walk may state one the others did not.
        if (
            verdict[0] is not None
            or record.unlocked is not None
            or member.is_encrypted
            or rewind is not None
        ):
            stream, digest_error = self._watch_unlocked(stream, member, verdict)
        parts = self._member_parts(
            stream,
            member.name,
            size=member.size,
            # A listed size is enforced, so a short stream raises TruncatedError and
            # a long one CorruptionError. A member listed with no size is read to the
            # end of its stream, and only its digests are checked.
            expected_size=member.size,
            expected_hashes=expected or None,
            verify_member=member,
            fill_size=member.size is None,
            checks_content=decoded.checked,
            custom_digests=record.custom,
            rewind_warning=rewind,
            # Counted where it is decoded (``_decoded_stream``), drain included.
            track_output=False,
            digest_error=digest_error,
        )
        if checks is not None:
            parts.return_failed = checks.return_failed
        return parts

    def _span_parts(
        self,
        member: ArchiveMember,
        record: _Span,
        stream: BinaryIO,
        *,
        check_size: bool = False,
    ) -> MemberStreamParts:
        """``member``'s parts over ``stream``, its data window or view.

        A pass's window (:class:`_SpanWindow`, or the :class:`MemberDataView` a
        handoff falls back to) raises ``TruncatedError`` at a cut itself, so with no
        digest the member gets no verifier to read through, when its listed size is
        its data length. The walk makes them equal for a file and for a directory
        that stores data: it refuses a span whose listed size differs and fills an
        unset size from it (:meth:`_take_span_checked`). A directory that lists a
        size and stores nothing also gets a stream (``pass_has_data``), and its size
        is checked above the window, as it is for a plain view (``check_size``,
        ``open()``), which ends short at a cut."""
        expected = record.expected if record.expected is not None else member.hashes
        digest_error: Callable[[CorruptionError], ArchiveyError] | None = None
        if record.unlocked is not None:
            stream, digest_error = self._watch_unlocked(
                stream, member, [record.unlocked]
            )
        return self._member_parts(
            stream,
            member.name,
            size=member.size,
            expected_size=(
                member.size if check_size or member.size != record.length else None
            ),
            expected_hashes=expected or None,
            verify_member=member,
            # A window and a view both stop at the data's end.
            bounded=True,
            custom_digests=record.custom,
            # A layer a codec decodes draws there, members skipped on the way too.
            draw_budget=not record.layer.drawn,
            digest_error=digest_error,
        )

    @override
    def _cost(self, info: ReaderArchiveInfo) -> CostReceipt:
        assert self._source is not None
        capability = (
            StreamCapability.SEEKABLE
            if self._source.seekable()
            else StreamCapability.FORWARD_ONLY
        )
        if self._compressed:
            # One compression stream over all members, as a compressed TAR. A walk
            # that decompresses part-way is not known to until it gets there, so its
            # plugin says so up front with ``ReaderArchiveInfo.is_solid``.
            return CostReceipt(
                listing_cost=ListingCost.REQUIRES_DECOMPRESSION,
                access_cost=AccessCost.SOLID,
                stream_capability=capability,
                solid_block_count=1,
            )
        # A sequential plugin declares is_solid when its members share one decode
        # (compression that starts part-way), so the later headers sit inside it.
        # A walk whose data reads the archive on demand lists from a header at the
        # start, before any of that decode.
        if self._sequential.data_on_demand:
            listing = ListingCost.INDEXED
        elif info.is_solid:
            listing = ListingCost.REQUIRES_DECOMPRESSION
        else:
            listing = ListingCost.REQUIRES_SCANNING
        return CostReceipt(
            listing_cost=listing,
            access_cost=AccessCost.SOLID if info.is_solid else AccessCost.DIRECT,
            stream_capability=capability,
            solid_block_count=None,
        )

    def _release_streams(self) -> None:
        """Close the streams this adapter made. Safe to call more than once."""
        try:
            with self._data_walk_lock:
                idle, self._idle_data_walks = self._idle_data_walks, []
            for data_walk in idle:
                self._close_data_walk(data_walk, guard=False)
            decoded, self._listing_decoded = self._listing_decoded, None
            if decoded is not None:
                with suppress(Exception):
                    decoded.close()
            self._listing_walk.close()
        finally:
            try:
                if self._owned_stream is not None:
                    owned, self._owned_stream = self._owned_stream, None
                    owned.close()
            finally:
                try:
                    # Innermost first: a layer reads the one it was opened over.
                    streams, self._layer_streams = self._layer_streams, []
                    self._layer_sources.clear()
                    self._layer_codecs.clear()
                    self._walk_layer_codecs.clear()
                    # Every stream is closed even when one close raises. The first
                    # error propagates and each later one is added to it as a note:
                    # ExitStack would keep only the last, with no __context__.
                    failures: list[BaseException] = []
                    for stream in reversed(streams):
                        try:
                            stream.close()
                        # A caller's stop too: the other layers still close, and the
                        # stop is what propagates.
                        except (Exception, CallerStop) as err:  # noqa: BLE001 — re-raised after the rest close
                            failures.append(err)
                    if failures:
                        first = next(
                            (f for f in failures if isinstance(f, CallerStop)),
                            failures[0],
                        )
                        for err in failures:
                            if err is not first:
                                as_raised_to_caller(first).add_note(
                                    "closing another layer failed: "
                                    + exception_detail(
                                        as_raised_to_caller(err), with_type=True
                                    )
                                )
                        raise first
                finally:
                    try:
                        if self._salvage_segments is not None:
                            # The later segments' streams; the codec stream is
                            # segment 1, closed below.
                            self._salvage_segments.stream.close()
                    finally:
                        if self._codec_stream is not None:
                            codec, self._codec_stream = self._codec_stream, None
                            codec.close()

    @override
    def _close_archive(self) -> None:
        # A walk taken at open and never listed is still suspended in the plugin's
        # walk(): finish it first, so its own cleanup runs before close() and over an
        # open stream, not later in the collector. It never ran in _iter_members, so
        # the reports its first step held are sent here, as for a walk stopped
        # part-way: recorded, never raised. A caller's stop raised by these reports is
        # dropped too: the caller is closing the reader, so nothing is left to stop.
        try:
            if self._open_walk is not None:
                walk, first = self._open_walk
                close = getattr(walk, "close", None)
                self._open_walk = None
                try:
                    try:
                        # The first span's data is archivey's once yielded
                        # (``MemberSpan.data``): closed before the walk moves on.
                        if isinstance(first, MemberSpan) and first.data is not None:
                            with self._translated_errors(), self._handle_guard():
                                first.data.close()
                    finally:
                        if close is not None:
                            with self._translated_errors(), self._handle_guard():
                                close()
                finally:
                    self._send_unyielded_reports(may_raise=False)
        finally:
            try:
                super()._close_archive()
            finally:
                with self._handle_guard():
                    self._release_streams()


def _digest_values(digests: object) -> tuple[tuple[object, object], ...]:
    """``digests`` (a ``MemberDigest`` tuple, unchecked yet) as ``(name, expected)``
    pairs, for comparing two opens: a digest's hasher factory may be a new callable
    each time."""
    if not isinstance(digests, tuple):
        return (("", digests),)
    return tuple((getattr(d, "name", d), getattr(d, "expected", None)) for d in digests)


def _call(fn: Callable[[], _T]) -> _T:
    """Run a plugin callback where its guards are already held (a walk step)."""
    return fn()


# What ``next()`` returns at the end of a plugin's iterator, where ``None`` would hide a
# ``None`` the plugin yields: that one reaches the type checks and is reported.
_END = object()

_P = ParamSpec("_P")
_T = TypeVar("_T")


# The ``MemberDigest`` names archivey computes itself, with its own hasher.
_ALGORITHMS = {str(algorithm): algorithm for algorithm in HashAlgorithm}

# The stream formats ``ReaderContext.decompress(one_stream=True)`` reads: those whose
# decoder refuses a byte after its end, as a ZIP or 7z member's does (under rapidgzip,
# zlib streams with a forged last trailer read as one, as in a ZIP member). gzip, whose
# decoders skip what follows its last member, and the others are refused there.
_ONE_STREAM_FORMATS = frozenset(
    {
        StreamFormat.ZLIB,
        StreamFormat.BZIP2,
        StreamFormat.XZ,
        StreamFormat.LZMA_ALONE,
        StreamFormat.ZSTD,
        StreamFormat("lz4"),
        StreamFormat("br"),
    }
)

# The methods ``ReaderContext.decompress`` decodes. PPMd, the branch filters and RAR
# need parameters or framing a plain method name cannot carry.
_PLUGIN_CODECS: dict[CompressionAlgorithm, Codec] = {
    CompressionAlgorithm.STORED: Codec.STORED,
    CompressionAlgorithm.DEFLATE: Codec.DEFLATE,
    CompressionAlgorithm.DEFLATE64: Codec.DEFLATE64,
    CompressionAlgorithm.BZIP2: Codec.BZIP2,
    CompressionAlgorithm.ZSTD: Codec.ZSTD,
    CompressionAlgorithm("lz4"): Codec.LZ4,
    CompressionAlgorithm("brotli"): Codec.BROTLI,
    CompressionAlgorithm.LZMA: Codec.LZMA,
    CompressionAlgorithm.LZMA2: Codec.LZMA2,
    CompressionAlgorithm.XZ: Codec.XZ,
    CompressionAlgorithm("lzo"): Codec.LZO,
    CompressionAlgorithm("lzw"): Codec.UNIX_COMPRESS,
    CompressionAlgorithm("bzip3"): Codec.BZIP3,
}


class _PluginBackend(ReadBackend):
    """Base of the backend class :func:`_backend_class` builds for each entry."""

    HANDLER: ClassVar[str | type[FormatHandler]]
    """The handler, or its dotted path until the first open of the format."""

    LOAD: ClassVar[Callable[[str], object]] = staticmethod(load)
    """What imports ``HANDLER``: an installed package's own loader, which runs only that
    package's files."""

    @classmethod
    def handler(cls) -> type[FormatHandler]:
        """The handler this backend reads with, imported now if it was not yet."""
        if isinstance(cls.HANDLER, str):
            handler = cls.LOAD(cls.HANDLER)
            assert isinstance(handler, type) and issubclass(handler, FormatHandler)
            cls.HANDLER = handler
        return cls.HANDLER

    @classmethod
    def handler_for_open(cls, archive_name: str | None) -> type[FormatHandler]:
        """:meth:`handler`, where a package that cannot be used is the caller's to
        hear about: one refused, or one whose module imports something missing."""
        try:
            return cls.handler()
        except (PluginRefusedError, ImportError) as exc:
            if cls.PROVIDER is None:
                raise
            reason = (
                str(exc)
                if isinstance(exc, PluginRefusedError)
                else f"importing {cls.HANDLER} failed: {exc}"
            )
            fmt = cls.FORMATS[0]
            raise PackageNotInstalledError(
                f"Format {fmt.display_name} is not available: the package "
                f"{cls.PROVIDER} cannot be used: {reason}",
                missing=(
                    MissingComponent(
                        cls.PROVIDER, f"pip install {cls.PROVIDER}", reason=reason
                    ),
                ),
                source_format=fmt,
                archive_name=archive_name,
            ) from exc

    @classmethod
    def _stub_scan(cls) -> tuple[tuple[ScanNeedle, ...], HitValidator] | None:
        """What an open scans for past a stub: ``None`` for a format with none."""
        if not cls.SFX_PARSER_SCANS or cls.SFX_HIT_VALIDATOR is None:
            return None
        needles = tuple(ScanNeedle(sig.magic, sig.offset) for sig in cls.SFX_MAGIC)
        return needles, cls.SFX_HIT_VALIDATOR

    @override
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
    ) -> _PluginAdapter:
        handler = self.handler_for_open(archive_name)
        common = (
            handler(),
            source,
            format,
            streaming,
            encoding if self.USES_ENCODING else None,
            archive_name,
            config,
        )
        options: dict[str, Any] = {
            "collector": collector,
            "member_streams": member_streams,
            "open_site": open_site,
            "passwords": passwords,
            "supports_password": self.SUPPORTS_PASSWORD,
        }
        reader: _PluginAdapter
        if issubclass(handler, SequentialFormatHandler):
            reject_start_offset(
                start_offset, format, archive_name, end_offset, program_resources
            )
            reader = SequentialReaderAdapter(*common, **options)
        else:
            # Only a built-in format that declares SFX magic is handed a region, which
            # its reader reads as the whole source (``IndexedReaderAdapter``).
            if not self.SFX_MAGIC:
                reject_start_offset(
                    start_offset, format, archive_name, end_offset, program_resources
                )
            reader = IndexedReaderAdapter(
                *common,
                region=(start_offset, end_offset),
                program=program_resources,
                stub_scan=self._stub_scan(),
                **options,
            )
        # The packages the handler reads with: a plugin's ``requires``.
        for library in (self.OPTIONAL_DEPENDENCY, *self.REQUIRED_MODULES):
            if library is not None:
                reader._usage.note_backend("library", str(library), format.display_name)
        return reader


class _SourceRaised(BaseException):
    """Carries ``error``, which the source raised in a read that a plugin's check made,
    past the ``except`` clauses that take a failing check for no match, the check's own
    among them."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


def source_read(read: Callable[_P, _T]) -> Callable[_P, _T]:
    """``read`` for a plugin's check to call: what the source raises (a stop of the
    caller's, a closed file) is no failure of the check, and ends the detection as in
    any other read (:func:`source_errors_out`). A call that ``read`` does not take, or
    an argument that is no offset or length, is the check's own mistake, refused before
    the read."""
    takes = inspect.signature(read)

    def carried(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        takes.bind(*args, **kwargs)  # its ``TypeError`` is the check's
        for value in (*args, *kwargs.values()):
            if not isinstance(value, int) or not 0 <= value <= sys.maxsize:
                raise ArchiveyUsageError(
                    "a detection read takes offsets and lengths of 0 or more, "
                    f"got {value!r}"
                )
        try:
            return read(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - carried to source_errors_out()
            raise _SourceRaised(exc) from None

    return carried


@contextmanager
def source_errors_out() -> Generator[None]:
    """Raise what a :func:`source_read` in the block carries as itself."""
    try:
        yield
        return
    except _SourceRaised as carrier:
        error = carrier.error
    raise error


def prefix_probe(probe: object) -> ContentProbe:
    """Adapt a plugin's ``probe(prefix)`` to the registry's probe shape.

    The plugin gets the peeked prefix only: no ``read_at`` and no decode allowance, so
    it cannot make detection read more of an untrusted source. A codec's probe with a
    parameter named ``context`` is called with ``context=``, a
    :class:`~archivey.formats.ProbeContext` held to the detection budget
    (``codec_adapter``), and a ``ResourceLimitError`` from it propagates: "can't
    tell", which detection records. Its answer must be a
    verdict (``REJECTED``, ``GUESS`` or ``PROBABLE``). Any other answer, ``None``, a
    bool or ``CERTAIN`` among them, is a plugin bug and taken as no match, logged as a
    probe that raises is.
    """
    assert callable(probe)
    # Per registration, so the probe need not be hashable and nothing outlives it.
    warned = False

    def content_probe(
        prefix: bytes,
        /,
        *,
        source_length: int | None = None,
        read_at: Callable[[int, int], bytes | None] | None = None,
        charge_decode: Callable[[int], bool] | None = None,
        isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES,
        decoder_limits: DecoderLimits = DecoderLimits(),
        context: object = None,
    ) -> ProbeVerdict:
        nonlocal warned
        # A probe that raises (a struct.unpack past a short prefix, say) is no match:
        # one plugin must not change how unrelated input fails to be detected. Out of
        # memory and OS errors are not the probe's parsing, and propagate as everywhere.
        try:
            verdict = (
                probe(prefix) if context is None else probe(prefix, context=context)
            )
        except (MemoryError, OSError):
            raise
        except Exception as exc:
            if context is not None and isinstance(exc, ResourceLimitError):
                raise  # the context's decoder is over the caller's limit: "can't tell"
            # WARNING the first time, so its author sees the bug; DEBUG after that, so
            # a bad plugin does not flood every detection.
            detection_logger.log(
                logging.DEBUG if warned else logging.WARNING,
                "plugin probe %r raised; taken as no match",
                probe,
                exc_info=True,
            )
            warned = True
            return PROBE_REJECTED
        # By identity, so an unhashable answer is a plugin bug too, not a TypeError.
        for known in PROBE_VERDICTS:
            if verdict is known:
                return known
        detection_logger.log(
            logging.DEBUG if warned else logging.WARNING,
            "plugin probe %r answered %r, not REJECTED, GUESS or PROBABLE; taken as no match",
            probe,
            verdict,
        )
        warned = True
        return PROBE_REJECTED

    return content_probe


def _check_plugin(plugin: type[FormatHandler]) -> ArchiveFormat:
    """Refuse a handler ``register_format`` cannot take, before anything is
    registered; return its format.

    The handler must be one of the two shapes, with a new container name
    and an ``UNCOMPRESSED`` stream. Its ``format=`` spellings and extensions (with a
    sequential format's compressed pairs) must be new, so registering it never
    changes what an existing spelling or extension means.
    """
    if not (
        isinstance(plugin, type)
        and issubclass(plugin, (IndexedFormatHandler, SequentialFormatHandler))
    ):
        raise ArchiveyUsageError(
            "register_format() takes an IndexedFormatHandler or a "
            f"SequentialFormatHandler subclass, got {plugin!r}"
        )
    fmt = getattr(plugin, "format", None)
    if not isinstance(fmt, ArchiveFormat):
        raise ArchiveyUsageError(
            f"{plugin.__name__}.format must be an ArchiveFormat, got {fmt!r}"
        )
    sequential = issubclass(plugin, SequentialFormatHandler)
    if fmt.stream != StreamFormat.UNCOMPRESSED:
        raise ArchiveyUsageError(
            f"{plugin.__name__}.format must have an UNCOMPRESSED stream: "
            + (
                "archivey adds the compressed forms of a sequential format itself"
                if sequential
                else "an indexed format inside a compression stream is not supported"
            )
        )
    check_requires(plugin.__name__, plugin.requires)
    if plugin.probe is not None and not callable(plugin.probe):
        raise ArchiveyUsageError(f"{plugin.__name__}.probe must be callable or None")
    for magic in plugin.magic:
        if magic.offset < 0 or not magic.data:
            raise ArchiveyUsageError(
                f"{plugin.__name__}: magic {magic!r} needs a non-negative offset "
                "and at least one byte"
            )
    entry = entry_of(plugin)
    _check_entry(plugin.__name__, entry)
    for ext, owner in _taken_extensions(entry).items():
        raise ArchiveyUsageError(
            f"{plugin.__name__}: extension {ext!r} is already claimed by "
            f"{owner.display_name}"
        )
    return fmt


def _check_entry(who: str, entry: HandlerEntry) -> None:
    """Refuse a format of ``who`` (a handler, or an installed package) that archivey
    cannot take beside the ones it has: an extension is no end of a file name, its name
    or a ``format=`` spelling is another's, or a signature of a sequential format ends
    too late."""
    fmt = entry.format
    for ext in entry.extensions:
        # A further dot is legal here, where a codec's extension refuses it: ``.tar.gz``
        # is a format's. A separator is in no file's last name component, for either.
        if not ext.startswith(".") or len(ext) < 2 or "/" in ext or "\\" in ext:
            raise ArchiveyUsageError(
                f"{who}: extension {ext!r} must be a dot followed by at least one "
                "character, with no path separator"
            )
    get_registry().check_new_name(who, fmt.container)
    for each in (fmt, *(compressed_formats(fmt) if entry.sequential else ())):
        clash = plugin_spelling_clash(each)
        if clash is not None:
            spelling, owner = clash
            raise ArchiveyUsageError(
                f"{who}: format= spelling {spelling!r} already names "
                f"{owner.display_name}; choose a container name no "
                "format uses"
            )
    for offset, data in entry.magic:
        end = offset + len(data)
        if entry.sequential and end > INNER_CONTAINER_PROBE_BYTES:
            # Detection finds a sequential format inside a compression stream by this
            # magic, in the bytes it already decodes for TAR's: one that ends later
            # would make it decode more.
            raise ArchiveyUsageError(
                f"{who}: magic 0x{data.hex()} at offset {offset} ends at byte {end}; a "
                "sequential format's magic must end within the first "
                f"{INNER_CONTAINER_PROBE_BYTES} bytes"
            )


def _taken_extensions(entry: HandlerEntry) -> dict[str, ArchiveFormat]:
    """The extensions of ``entry``, and those of a sequential format's compressed pairs,
    that another format has, with that format."""
    claimed = {
        ext.lower(): owner for ext, owner in get_registry().extension_map().items()
    }
    return {
        ext: owner
        for ext in _extensions(entry)
        if (owner := claimed.get(ext.lower())) is not None
    }


def _check_loaded(entry: HandlerEntry, provider: str, handler: object) -> None:
    """Refuse an installed package's handler that is not what its manifest says.

    archivey goes by the manifest, so what only the handler says would have no effect.
    The manifest may say more, and an attribute at its default says nothing."""
    fmt = entry.format
    shape = SequentialFormatHandler if entry.sequential else IndexedFormatHandler
    if not (isinstance(handler, type) and issubclass(handler, shape)):
        problem = f"is no {shape.__name__}"
    elif getattr(handler, "format", None) != fmt:
        problem = f"does not read {fmt.display_name}"
    else:
        try:
            differ = _unsaid(entry, entry_of(handler))
        except Exception as exc:  # noqa: BLE001 - nothing has checked the class yet
            problem = f"has a class attribute archivey cannot read: {exc}"
        else:
            if not differ:
                return
            problem = f"says something else for {', '.join(differ)}"
    raise PluginRefusedError(
        f"{provider} names {entry.handler} in its manifest, which {problem}"
    )


def _unsaid(entry: HandlerEntry, said: HandlerEntry) -> list[str]:
    """What a handler sets, by its own entry ``said``, and its manifest leaves out."""
    return [
        f"{attribute} ({key} in the manifest)"
        for attribute, key, has, wants in (
            ("extensions", "extensions", said.extensions, entry.extensions),
            ("magic", "signatures", said.magic, entry.magic),
            ("probe", "probe", said.probe is not None, entry.probe is not None),
            (
                "supports_password",
                "password",
                said.supports_password,
                entry.supports_password,
            ),
            ("uses_encoding", "encoding", said.uses_encoding, entry.uses_encoding),
            ("requires", "requires", said.requires, entry.requires),
            ("install_hint", "install_hint", said.install_hint, entry.install_hint),
            (
                "non_seekable_reason",
                "non_seekable_reason",
                said.non_seekable_reason,
                entry.non_seekable_reason,
            ),
        )
        if has and not _covers(wants, has)
    ]


def _covers(wants: object, has: object) -> bool:
    """Whether the manifest's value says all the handler's does."""
    if isinstance(has, tuple):
        return isinstance(wants, tuple) and set(has) <= set(wants)
    return has == wants


def register_alternative(
    registry: BackendRegistry,
    entry: HandlerEntry,
    *,
    provider: str,
    load: Callable[[str], object],
) -> str | None:
    """Keep a format of the installed package ``provider`` that another reader has, for
    a call that names the package in ``FormatPolicy.replace``; return what to tell a
    person. ``None``, with nothing kept, when no other reader has the format.

    The file is found by the signatures of the registered reader, so those of ``entry``
    are not used.
    """
    container = entry.format.container
    default = registry.registered_reader(entry.format)
    owner = registry.provider_of(container)
    if default is None or container in UNREPLACEABLE or owner == provider:
        return None
    who = f"the format {container.value!r} of {provider}"
    if entry.sequential != default.STREAM_PAIRS:
        raise ArchiveyUsageError(
            f"{who}: {owner or 'another plugin'} has it as a format that is "
            f"{'' if default.STREAM_PAIRS else 'not '}read in one pass"
        )
    if entry.salvage:
        raise ArchiveyUsageError(_salvage_refusal(who))
    written = entry
    entry = replace(entry, extensions=(), magic=(), probe=None, refines=())

    def checked(path: str) -> object:
        loaded = load(path)
        _check_loaded(written, provider, loaded)
        return loaded

    registry.add_alternative(
        provider, _backend_class(entry, provider=provider, load=checked)
    )
    return (
        f"{who} is not the default, because {owner or 'another plugin'} has that "
        f"format: FormatPolicy(replace={{{container!r}: {provider!r}}}) reads "
        "with it"
    )


def _salvage_refusal(who: str) -> str:
    """The search is not public, so another package's claim would be false."""
    return (
        f"{who}: 'salvage' is for archivey's own packages, since the search it "
        "promises is not public"
    )


def register_found(
    registry: BackendRegistry,
    entry: HandlerEntry,
    *,
    provider: str,
    load: Callable[[str], object],
) -> list[str]:
    """Register a format of the installed package ``provider``, whose code ``load``
    imports; return what was left out of it.

    An extension is weak evidence, which unrelated formats share, so one that is taken
    is left out alone. A name or a signature that is taken refuses the format.
    """
    who = f"the format {entry.format.container.value!r} of {provider}"
    written, import_code = entry, load

    def load(path: str) -> object:
        loaded = import_code(path)
        if path == written.handler:
            _check_loaded(written, provider, loaded)
        return loaded

    if registry.hinted_package(entry.format.container) == provider:
        return _register_hinted(registry, who, entry, provider=provider, load=load)
    _check_entry(who, entry)
    taken = {(sig.offset, sig.magic): sig.format for sig in registry.magic_entries()}
    for offset, data in entry.magic:
        owner = taken.get((offset, data))
        if owner is not None:
            raise ArchiveyUsageError(
                f"{who}: its signature 0x{data.hex()} at offset {offset} is "
                f"{owner.display_name}'s"
            )
    if entry.salvage:
        # After the checks of its name and signatures, which no change to this key
        # would pass.
        raise ArchiveyUsageError(_salvage_refusal(who))
    left_out: dict[str, ArchiveFormat] = {}
    for ext in entry.extensions:
        # ``.ace``, or a pair made from it (``.ace.gz``).
        for owner in _taken_extensions(replace(entry, extensions=(ext,))).values():
            left_out.setdefault(ext, owner)
    entry = replace(
        entry, extensions=tuple(e for e in entry.extensions if e not in left_out)
    )
    # A format takes files from another only within one package: the manifest names
    # formats of its own alone, and one of those may have been refused.
    ours = [
        b for b in entry.refines if registry.provider_of(b[0].container) == provider
    ]
    register_entry(
        registry, replace(entry, refines=tuple(ours)), provider=provider, load=load
    )
    return [
        *(
            f"{who}: its extension {ext!r} is {owner.display_name}'s, so it is not used"
            for ext, owner in left_out.items()
        ),
        *unreached_signatures(who, entry.magic),
    ]


def unreached_signatures(who: str, magic: Iterable[tuple[int, bytes]]) -> list[str]:
    """What to tell the author of each signature that ends past the far window.

    Detection reads ``max_far_bytes`` for a signature further in, and archivey's three
    budgets all set it to the end of an ISO image's. A signature that ends later is
    kept, and matches only under a budget a caller builds with a wider window, so it is
    a problem to report and no reason to refuse the format.
    """
    window = BALANCED_BUDGET.max_far_bytes
    return [
        f"{who}: its signature 0x{data.hex()} at offset {offset} ends at byte "
        f"{offset + len(data)}, past the {window} bytes detection reads for a "
        "signature by default, so it finds the format only when the caller's "
        "detection budget sets a wider max_far_bytes"
        for offset, data in magic
        if offset + len(data) > window
    ]


def register_hint(registry: BackendRegistry, entry: HandlerEntry) -> None:
    """Keep the place of a format that a package of its own reads
    (``format_table.HINTED_FORMATS``): its name, signatures and extensions, with a
    stand-in for the reader."""
    assert isinstance(entry.handler, str)
    # Compared with the installed packages' names, which are in this form.
    assert entry.handler == provider_name(entry.handler, call="", param="")
    backend = _backend_class(entry, provider=entry.handler)
    backend.READS_FOR = entry.handler
    # A probe here is archivey's own (``hint_checks``), as the table has no other code.
    backend.CORE_PROBES = entry.probe is not None
    registry.register_hinted(backend)
    registry.set_provider(entry.format.container, entry.handler)
    for each in _spelled(entry):
        add_plugin_spellings(each)


def _register_hinted(
    registry: BackendRegistry,
    who: str,
    entry: HandlerEntry,
    *,
    provider: str,
    load: Callable[[str], object],
) -> list[str]:
    """Register a format in the place archivey keeps for ``provider``.

    Detection goes by archivey's own signatures, trailers and extensions, so a file is
    the same format whether or not the package is installed. One that only the package
    lists is left out and reported: the package is newer than archivey's table.
    """
    kept = registry.registered_reader(entry.format)
    if kept is None or kept.READS_FOR is None:
        raise ArchiveyUsageError(f"{who}: it is registered already")
    if entry.sequential != kept.STREAM_PAIRS:
        raise ArchiveyUsageError(
            f"{who}: archivey knows it as a format that is "
            f"{'' if kept.STREAM_PAIRS else 'not '}read in one pass"
        )
    magic = tuple((sig.offset, sig.magic) for sig in kept.MAGIC)
    extensions = tuple(kept.EXTENSIONS)
    known_bases = [base for base, _ in kept.MAGIC_REFINEMENTS]
    unknown = [
        *(
            f"signature 0x{d.hex()} at offset {o}"
            for o, d in entry.magic
            if (o, d) not in magic
        ),
        *(f"extension {ext!r}" for ext in entry.extensions if ext not in extensions),
        *(
            f"refinement of {base.container.value!r}"
            for base, _ in entry.refines
            if base not in known_bases
        ),
    ]
    # Every signal that is data stays the table's.
    entry = replace(
        entry,
        magic=magic,
        extensions=extensions,
        trailers=kept.TRAILER,
        refines=tuple(each for each in entry.refines if each[0] in known_bases),
        behind_stub=bool(kept.SFX_MAGIC),
        stub_parser_scans=kept.SFX_PARSER_SCANS,
    )
    backend = _backend_class(entry, provider=provider, load=load)
    # archivey's own check of a hit, not the package's: the same file is found.
    if kept.SFX_HIT_VALIDATOR is not None:
        backend.SFX_HIT_VALIDATOR = staticmethod(kept.SFX_HIT_VALIDATOR)
    if kept.CORE_PROBES:
        backend.CONTENT_PROBES = kept.CONTENT_PROBES
        backend.CORE_PROBES = True
    backend.HEADER_CHECKS = kept.HEADER_CHECKS
    registry.register_hinted(backend)
    return [
        f"{who}: this archivey does not know its {each}, so it is not used"
        for each in unknown
    ]


def _spelled(entry: HandlerEntry) -> tuple[ArchiveFormat, ...]:
    """What a plugin's format is called by: itself, and its compressed pairs."""
    pairs = compressed_formats(entry.format) if entry.sequential else ()
    return (entry.format, *pairs)


def takes_keyword(
    function: Callable[..., object], name: str, *, only: bool = False
) -> bool:
    """Whether ``function`` names a parameter ``name`` that can be passed by keyword,
    which is how a plugin's function opts into an argument it need not take. With
    ``only``, one that can be passed no other way."""
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return False
    parameter = signature.parameters.get(name)
    if parameter is None:
        return False
    return parameter.kind is inspect.Parameter.KEYWORD_ONLY or (
        not only and parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    )


def check_requires(name: str, requires: object) -> None:
    """Refuse a handler's ``requires`` given as one string, which would be read as one
    module per character. Shared by ``register_format``, ``register_codec`` and
    ``FormatPolicy(replace=)``."""
    if isinstance(requires, str):
        raise ArchiveyUsageError(f"{name}.requires must be a tuple of module names")


def compressed_formats(fmt: ArchiveFormat) -> tuple[ArchiveFormat, ...]:
    """``fmt`` inside each single-file compression stream archivey decodes now, as
    ``TAR_GZ`` is TAR inside gzip."""
    return tuple(
        ArchiveFormat(fmt.container, codec.stream_format)
        for codec in single_file_codecs()
        if codec.stream_format is not None
    )


def _extensions(entry: HandlerEntry) -> dict[str, ArchiveFormat]:
    """The entry's extensions, and for a sequential format each one followed by a
    compression stream's (``.cpio`` gives ``.cpio.gz``, ``.cpio.xz``, …)."""
    fmt = entry.format
    extensions = dict.fromkeys(entry.extensions, fmt)
    if entry.sequential:
        for codec in single_file_codecs():
            if codec.stream_format is None:
                continue
            pair = ArchiveFormat(fmt.container, codec.stream_format)
            for ext in entry.extensions:
                for codec_ext in codec.extensions:
                    extensions[f"{ext}{codec_ext}"] = pair
    return extensions


UNREPLACEABLE = frozenset(
    {
        ContainerFormat.DIRECTORY,
        ContainerFormat.RAW_STREAM,
        ContainerFormat.UNKNOWN,
        StreamFormat.UNCOMPRESSED,
    }
)
"""The containers that no reader of an archive file has, and the stream no codec has."""


def check_replacement(
    container: ContainerFormat | StreamFormat, plugin: object
) -> None:
    """Refuse a ``FormatPolicy(replace={container: plugin})`` entry that cannot be used.

    Run when the policy is built, so a bad plugin fails before any open.
    """
    call = "FormatPolicy(replace=…)"
    if isinstance(plugin, str):
        _check_replacing_package(container, plugin, call)
        return
    if isinstance(container, StreamFormat):
        raise _UsageTypeError(
            f"{call} takes the name of an installed package for {container!r}, got "
            f"{plugin!r}."
        )
    if container not in replaceable_containers():
        names = ", ".join(
            sorted(f"ContainerFormat.{c.name}" for c in replaceable_containers())
        )
        raise _UsageValueError(
            f"{call} cannot replace ContainerFormat.{container.name} with a handler "
            f"class; that takes {names}."
        )
    if isinstance(plugin, type) and issubclass(plugin, SequentialFormatHandler):
        raise _UsageValueError(
            f"{call}: {plugin.__name__} is a SequentialFormatHandler; a replacement "
            "reads an indexed container and subclasses IndexedFormatHandler."
        )
    if not (isinstance(plugin, type) and issubclass(plugin, IndexedFormatHandler)):
        raise _UsageTypeError(
            f"{call} takes an IndexedFormatHandler subclass or the name of an "
            f"installed package for ContainerFormat.{container.name}, got {plugin!r}."
        )
    name = plugin.__name__
    expected = ArchiveFormat(container, StreamFormat.UNCOMPRESSED)
    fmt = getattr(plugin, "format", None)
    if fmt != expected:
        raise _UsageValueError(
            f"{call}: {name}.format must be {expected!r} to replace "
            f"ContainerFormat.{container.name}, got {fmt!r}."
        )
    if plugin.extensions or plugin.magic or plugin.probe is not None:
        raise _UsageValueError(
            f"{call}: {name} declares extensions, magic or a probe. A replacement is "
            "found by the built-in detection and declares none."
        )
    check_requires(name, plugin.requires)


def _check_replacing_package(
    container: ContainerFormat | StreamFormat, package: str, call: str
) -> None:
    """Refuse what no installed package could make right. Whether the package is there
    is the open's question (:func:`missing_alternative`)."""
    if container in UNREPLACEABLE:
        raise _UsageValueError(
            f"{call} cannot replace {type(container).__name__}.{container.name}, which "
            "is no format of a file."
        )
    if package == CORE_PROVIDER and is_plugin_name(container):
        raise _UsageValueError(
            f"{call} got {CORE_PROVIDER!r} for {container!r}, which archivey does not "
            "read itself: name the package that does."
        )


@functools.cache
def replacement_backend(plugin: type[FormatHandler]) -> type[ReadBackend]:
    """The backend that reads a built-in container with ``plugin``, built once per
    plugin class. It is not registered, so detection never sees it."""
    return _backend_class(entry_of(plugin))


def replacement_name(backend: type[ReadBackend]) -> str:
    """What a message calls the reader ``FormatPolicy.replace`` names: the package, or
    the handler class."""
    if backend.PROVIDER is not None:
        return backend.PROVIDER
    return cast("type[_PluginBackend]", backend).handler().__name__


@functools.cache
def missing_alternative(
    container: ContainerFormat, provider: str, sequential: bool
) -> type[ReadBackend]:
    """The stand-in for a package that ``FormatPolicy.replace`` names and that has no
    reader for ``container`` here. ``autoload.missing_package`` says why at the open."""
    entry = HandlerEntry(provider, ArchiveFormat(container), sequential=sequential)
    backend = _backend_class(entry, provider=provider)
    backend.READS_FOR = provider
    return backend


def _backend_class(
    entry: HandlerEntry,
    *,
    provider: str | None = None,
    load: Callable[[str], object] = load,
) -> type[_PluginBackend]:
    """The :class:`ReadBackend` subclass that reads ``entry``'s format.

    It translates the entry into the class attributes the registry and detection read
    (``FORMATS``, ``EXTENSIONS``, ``MAGIC``, ``CONTENT_PROBES``, ...), and its
    ``open_read`` builds the adapter. Code the entry names by path (the handler, a
    probe, a refinement check, a stub validator) is imported on its first use, not here,
    with ``load``. ``provider`` is the installed package the entry comes from.
    """
    fmt = entry.format
    sequential = entry.sequential
    magic = tuple(MagicSignature(offset, data, fmt) for offset, data in entry.magic)
    attrs: dict[str, object] = {
        "HANDLER": entry.handler,
        "LOAD": staticmethod(load),
        "PROVIDER": provider,
        "FORMATS": (fmt,),
        # A sequential format reads through every single-file compression stream;
        # the registry makes those pairs, so a codec registered later has one too.
        "STREAM_PAIRS": sequential,
        "PAIR_EXTENSIONS": entry.extensions if sequential else (),
        "EXTENSIONS": dict.fromkeys(entry.extensions, fmt),
        "MAGIC": magic,
        "INNER_MAGIC": magic if sequential else (),
        "CONTENT_PROBES": (
            (
                (
                    fmt,
                    prefix_probe(
                        _lazy(entry.probe, functools.partial(load_probe, load=load))
                    ),
                ),
            )
            if entry.probe is not None
            else ()
        ),
        "USES_ENCODING": entry.uses_encoding,
        "SUPPORTS_PASSWORD": entry.supports_password,
        # A sequential format reads a pipe in a streaming pass, so it has no reason
        # to refuse one.
        "SUPPORTS_STREAMING_NON_SEEKABLE": sequential,
        "INSTALL_HINT": entry.install_hint,
        "REQUIRED_MODULES": entry.requires,
        "TRAILER": entry.trailers,
        "MAGIC_REFINEMENTS": tuple(
            (base, _refinement_check(check, load, provider, api=entry.api))
            for base, check in entry.refines
        ),
        "SUPPORTS_SALVAGE": entry.salvage,
    }
    if not sequential:
        attrs["NON_SEEKABLE_REASON"] = (
            entry.non_seekable_reason or "its reader needs random access to the archive"
        )
    if entry.behind_stub:
        attrs["SFX_MAGIC"] = magic
        if entry.stub_validator is not None:
            attrs["SFX_HIT_VALIDATOR"] = staticmethod(_lazy(entry.stub_validator, load))
        attrs["SFX_PARSER_SCANS"] = entry.stub_parser_scans
    if entry.header_check is not None:
        attrs["HEADER_CHECKS"] = ((fmt, _lazy(entry.header_check, load)),)
    handler = entry.handler
    name = handler.rpartition(":")[2] if isinstance(handler, str) else handler.__name__
    return type(f"{name}Backend", (_PluginBackend,), attrs)


def _lazy(
    target: str | Callable[..., Any], load: Callable[[str], object] = load
) -> Callable[..., Any]:
    """``target``, or for a dotted path a function that imports the one it names on its
    first call, with ``load``, and calls it.

    That function's name is ``lazy <path>``, so a log line about it (a probe that
    raised) names the function it stands for.
    """
    if not isinstance(target, str):
        return target
    path = target
    loaded: list[Callable[..., Any]] = []

    def call(*args: Any, **kwargs: Any) -> Any:
        if not loaded:
            loaded.append(cast("Callable[..., Any]", load(path)))
        return loaded[0](*args, **kwargs)

    call.__name__ = call.__qualname__ = f"lazy {path}"
    return call


def load_probe(probe: str, load: Callable[[str], object] = load) -> object:
    """The probe that ``probe`` (``"module:name"``) names. A module that fails to load
    with an ``OSError`` (a shared library it needs is not there) raises ``ImportError``:
    :func:`prefix_probe` lets an ``OSError`` through as the source's, and this one is
    the package's."""
    try:
        return load(probe)
    except OSError as exc:
        raise ImportError(f"importing {probe} failed: {exc}") from exc


def _refinement_check(
    path: str,
    load: Callable[[str], object],
    provider: str | None,
    *,
    api: tuple[int, int] | None,
) -> Callable[..., bool] | None:
    """The check a refinement names, or ``None`` when the entry has none: the place
    kept for a package (``HandlerEntry.refines``).

    ``inflate`` came in plugin API 1.1, so a check of a package that asks for 1.0 is
    called with two arguments: a parameter of that name is its own."""
    if not path:
        return None
    # The function, and whether it takes ``inflate``: read once, at the first call.
    loaded: list[tuple[Callable[..., object], bool]] = []

    def check(
        peek: Callable[[int], bytes], name: str | None, *, inflate: Callable[..., Any]
    ) -> bool:
        """The check, imported at its first call, given ``inflate`` if it takes it."""
        if not loaded:
            function = cast("Callable[..., object]", load(path))
            offered = api is None or api >= (1, 1)
            takes_it = offered and takes_keyword(function, "inflate", only=True)
            loaded.append((function, takes_it))
        function, takes_inflate = loaded[0]
        if takes_inflate:
            return bool(function(peek, name, inflate=inflate))
        return bool(function(peek, name))

    if provider in (None, CORE_PROVIDER):
        return check

    def quiet(
        peek: Callable[[int], bytes], name: str | None, *, inflate: Callable[..., Any]
    ) -> bool:
        """An installed package's: one that fails says no, and the file stays the wider
        format, which the same package reads. What the source raises in ``peek`` is no
        failure of the check: it ends the detection. So an ``OSError`` that arrives here
        is the check's own (a data file its package lacks)."""
        with source_errors_out():
            try:
                return check(source_read(peek), name, inflate=inflate)
            except MemoryError:
                raise
            except ResourceUnavailableError as exc:
                # No decoder child could run: the check could not tell, as for a probe.
                detection_logger.info(
                    "refinement check %r could not run: %s", path, exc
                )
                return False
            except Exception as exc:  # noqa: BLE001 - as for a probe
                detection_logger.warning("refinement check %r failed: %r", path, exc)
                return False

    return quiet


def entry_of(handler: type[FormatHandler]) -> HandlerEntry:
    """The entry for a handler registered as a class: what it declares, as data, and
    the class and its probe themselves where core's table has their paths."""
    sequential = issubclass(handler, SequentialFormatHandler)
    return HandlerEntry(
        handler,
        handler.format,
        extensions=tuple(handler.extensions),
        magic=tuple((m.offset, m.data) for m in handler.magic),
        probe=handler.probe,
        supports_password=bool(handler.supports_password),
        requires=tuple(handler.requires),
        install_hint=handler.install_hint,
        sequential=sequential,
        uses_encoding=bool(handler.uses_encoding),
        # Not sequential, so indexed: ``_check_plugin`` and ``check_replacement`` admit
        # no other shape.
        non_seekable_reason=(
            None
            if sequential
            else cast("type[IndexedFormatHandler]", handler).non_seekable_reason
        ),
    )


def register_entry(
    registry: BackendRegistry,
    entry: HandlerEntry,
    *,
    provider: str | None,
    load: Callable[[str], object] | None = None,
) -> None:
    """Register in ``registry`` the format ``entry`` describes, built in or a plugin's.

    ``provider`` is who ships it, and the one difference: archivey's own
    (:data:`~archivey.internal.providers.CORE_PROVIDER`) goes among the built-in
    backends, and any other after them all, so a built-in signal always wins detection.
    A sequential format's compressed pairs get their spellings (``"ar.gz"``) either way;
    a plugin's format gets its own too, which a built-in one has from its constant.
    ``load`` imports the code of an installed package's entry.
    """
    backend = (
        _backend_class(entry)
        if load is None
        else _backend_class(entry, provider=provider, load=load)
    )
    pairs = compressed_formats(entry.format) if entry.sequential else ()
    if provider == CORE_PROVIDER:
        registry.register_reader(backend)
        assert (
            not pairs or entry.format.container in format_args.PAIR_SPELLED_CONTAINERS
        )
        spelled = pairs
    else:
        registry.register_plugin_backend(backend)
        registry.set_provider(entry.format.container, provider)
        spelled = _spelled(entry)
    for each in spelled:
        add_plugin_spellings(each)


def register_plugin(
    plugin: type[FormatHandler], *, provider: str | None = None
) -> None:
    """Check ``plugin`` and register its entry (``register_format``)."""
    provider = check_new_provider(provider, call="register_format()")
    _check_plugin(plugin)
    register_entry(get_registry(), entry_of(plugin), provider=provider)


def _settle_data_fields(member: ArchiveMember) -> None:
    """Make a plugin's member follow the rule every format lists by (member-model.md
    §Data fields): ``size``, ``compression`` and ``hashes`` describe the member's own
    data. Values are corrected, never refused, so a reader written before the rule
    lists by it too.

    A directory or a special file that declares no data, a hard link and an
    anti-item hold none: ``size`` 0, no compression, no digest. A hard link's bytes
    are its target's, whatever size the reader gave it. A symlink the reader gave no
    size gets the length of ``link_target`` in UTF-8 (bytes that were not UTF-8 count
    as the one byte they were); so does one whose target archivey reads from the
    member's data (``_read_link_target``).
    """
    member_type = member.type
    if member_type is MemberType.FILE:
        return
    if member_type is MemberType.SYMLINK:
        if member.size is None and member.link_target is not None:
            member.size = link_target_length(member.link_target)
        return
    if member.size and member_type in (MemberType.DIRECTORY, MemberType.OTHER):
        # The entry declares data (DR-25): what describes that data stays.
        return
    member.size = 0
    if member.compression:
        member.compression = ()
    if member.hashes:
        member.hashes = {}


def registered_needs() -> tuple[tuple[ContainerFormat, str, tuple[str, ...]], ...]:
    """Each plugin format's container, the name of its handler and the modules it
    requires, in registration order. Imports no handler."""
    needs: list[tuple[ContainerFormat, str, tuple[str, ...]]] = []
    for cls in get_registry().plugin_backends():
        handler = cast("type[_PluginBackend]", cls).HANDLER
        name = (
            handler.rpartition(":")[2] if isinstance(handler, str) else handler.__name__
        )
        needs.append((cls.FORMATS[0].container, name, cls.REQUIRED_MODULES))
    return tuple(needs)


@contextmanager
def registration_scope() -> Generator[None]:
    """Undo, on exit, every :func:`register_plugin` and ``register_codec`` made
    inside it.

    ``register_format`` is permanent by design, so this is for tests. It restores each
    table :func:`register_plugin` writes; a table that function comes to write is saved
    here too, next to the others.
    """
    from archivey.internal import autoload

    registry = get_registry()
    restore_registry = registry.save_plugin_state()
    restore_codecs = save_codec_state()
    restore_packages = autoload.save()
    spellings = dict(format_args._plugin_spellings)
    try:
        yield
    finally:
        restore_registry()
        restore_codecs()
        restore_packages()
        format_args._plugin_spellings.clear()
        format_args._plugin_spellings.update(spellings)
