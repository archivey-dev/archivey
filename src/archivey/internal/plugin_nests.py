"""``ReaderContext.open_nested``: the archives a plugin's format holds inside itself,
read by archivey's own readers and listed as the outer archive's members."""

from __future__ import annotations

import functools
import io
import threading
import weakref
from collections.abc import (
    Generator,
    Iterator,
)
from contextlib import nullcontext
from dataclasses import fields, replace
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    cast,
)

from archivey.config import ArchiveyConfig
from archivey.exceptions import (
    CorruptionError,
    PluginError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    MemberSpan,
    _TakenBytes,
    _TakenLayer,
    _TakenView,
    _view_of_taken,
)
from archivey.internal.base_reader import (
    BaseArchiveReader,
    ReadBackend,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.nesting import MAX_NESTED_DEPTH
from archivey.internal.open_request import OpenRequest
from archivey.internal.overrides import override
from archivey.internal.registry import get_registry
from archivey.internal.salvage import (
    SalvageRequest,
)
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.helper_streams import PrefixedStream
from archivey.internal.streams.streamtools import (
    CloseAlsoStream,
)
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
)

if TYPE_CHECKING:
    from archivey.internal.format_adapter import _PluginAdapter

# The walk steps ``ReaderContext.hold()`` tells apart (``_PluginAdapter._walk_step``).
LISTING = "listing"
REWALK = "rewalk"


_PUBLIC_MEMBER_FIELDS = tuple(
    f.name for f in fields(ArchiveMember) if not f.name.startswith("_")
)


def outer_copy(member: ArchiveMember) -> ArchiveMember:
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


class HeldInnerData(io.BytesIO):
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
        return b"", span._replace(data=HeldInnerData(b""))
    if not isinstance(data, NestedData):
        raise PluginError(
            "ReaderContext.read_nested() takes a span with the data open_nested() "
            "gave it"
        )
    held = data.read()
    return held, span._replace(data=HeldInnerData(held))


class NestedData(io.RawIOBase):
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
        nest: OpenNest | None = None,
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
        the listed member, for data read again (``_reopen``)."""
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


def on_demand(data: object) -> bool:
    """Whether the outer walk moves past a span's ``data`` without draining it, as past
    a ``data_on_demand`` reader's: an inner reader gets past its own members, from a
    pipe too, also past one it cannot decode."""
    return isinstance(data, NestedData)


class OpenNest:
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

    def open(self, inner: ArchiveMember, listed: ArchiveMember) -> NestedData:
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
        return NestedData(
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
    """An inner archive read again to reach a member (``_reopen``): its spans,
    and the place of the next one."""

    __slots__ = ("nest", "next_index", "spans")

    def __init__(self, nest: _Nest, spans: Iterator[MemberSpan]) -> None:
        self.nest = nest
        self.spans = spans
        self.next_index = 0

    def close(self) -> None:
        cast(Generator[MemberSpan, None, None], self.spans).close()


class PluginNests:
    """The inner archives of one plugin reader (``outer``), which the inner readers are
    opened for and report to.

    :meth:`open` and what it calls run inside a call into the plugin, under that call's
    lock. :meth:`note_listed`, :meth:`forget_unlisted` and :meth:`place_of` run outside
    it, on the thread that lists or opens, and touch only ``_members`` and
    ``_unlisted``. :meth:`_park` also runs when a member's data is closed, on any
    thread, so the parked walk has a lock of its own."""

    def __init__(
        self,
        outer: _PluginAdapter,
        *,
        records: bool,
        takes_given_inward: weakref.WeakSet[_TakenBytes],
    ) -> None:
        self._outer = outer
        # Whether the listing keeps where each member from an inner archive came from,
        # so ``open_member`` can read it again (an indexed reader; a sequential one
        # reaches inner data by walking again).
        self._records = records
        # ``PluginCodecs.takes_given_inward``.
        self._takes_given_inward = takes_given_inward
        # Iterators :meth:`open` returned, closed with the archive at the latest.
        self._iterators: weakref.WeakSet[Iterator[MemberSpan]] = weakref.WeakSet()
        # With ``records``: the members the listing took from an inner archive, by
        # member id, with that archive and the member's place in it, so ``open_member``
        # reaches it again (:meth:`_reopen`). Until the listing names a member, its
        # entry waits in ``_unlisted``, by the id() of the member object the span
        # carried.
        self._members: dict[int, tuple[_Nest, int]] = {}
        self._unlisted: dict[int, tuple[ArchiveMember, _Nest, int]] = {}
        # While the plugin's ``open_member`` runs for a member listed from an inner
        # archive: that archive, the member's place in it, and the member.
        self.reopening: tuple[_Nest, int, ArchiveMember] | None = None
        # The inner archive a reopen read last, parked once its member's data was
        # closed, so the next member of the same inner archive further on carries
        # on from it instead of reading the inner archive again from its start.
        self._idle: _NestWalk | None = None
        self._idle_lock = threading.Lock()

    def note_listed(self, member: ArchiveMember, index: int) -> None:
        """Keep the place of ``member``, which the listing numbers ``index``, if it
        came from an inner archive."""
        if self._unlisted:
            taken = self._unlisted.pop(id(member), None)
            if taken is not None and taken[0] is member:
                self._members[index] = (taken[1], taken[2])

    def forget_unlisted(self) -> None:
        """Drop the spans a plugin took from an inner archive and never yielded."""
        self._unlisted.clear()

    def place_of(
        self, member: ArchiveMember
    ) -> tuple[_Nest, int, ArchiveMember] | None:
        """What :attr:`reopening` is while the plugin opens ``member``."""
        member_id = member._member_id
        if not self._members or member_id is None:
            return None
        nest = self._members.get(member_id)
        return None if nest is None else (*nest, member)

    def close(self) -> None:
        with self._idle_lock:
            self._idle = None
        for spans in list(self._iterators):
            cast(Generator[MemberSpan, None, None], spans).close()

    def open(self, data: BinaryIO, fmt: ArchiveFormat) -> Iterator[MemberSpan]:
        """``ReaderContext.open_nested()``: archivey's reader for ``fmt`` over
        ``data``, working for this reader."""
        reopen = self.reopening if self._outer._walk_step is None else None
        if self._outer._walk_step is None and reopen is None:
            raise self._outer._plugin_error(
                "ReaderContext.open_nested() reads an inner archive only while walk() "
                "or iter_members() is listing, or while open_member() opens a member "
                "listed from an inner archive"
            )
        if not isinstance(fmt, ArchiveFormat):
            raise self._outer._plugin_error(
                f"ReaderContext.open_nested() takes an ArchiveFormat, not "
                f"{type(fmt).__name__}"
            )
        registry = get_registry()
        policy = self._outer._config.formats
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
        if self._outer._nest_level >= MAX_NESTED_DEPTH:
            raise UnsupportedFeatureError(
                f"{fmt.display_name} archive nested more than {MAX_NESTED_DEPTH} "
                "archives deep",
                source_format=fmt,
            )
        if reopen is not None:
            nest, place, listed = reopen
            return self._reopen(backend_cls, data, fmt, nest, place, listed)
        nest = (
            _Nest(self._outer._walk_index)
            if self._records and self._outer._walk_step == LISTING
            else None
        )
        # A walk started over to reach member data builds the inner reader again:
        # it salvages as the listing's did, and repeats none of its salvage records.
        # So does every walk of a reader that is itself built again: its own listing
        # walk reads what the first such reader's listing reported.
        spans = self._spans(
            backend_cls,
            data,
            fmt,
            first=self._outer._walk_index,
            nest=nest,
            repeat=self._outer._salvage_mode.repeat
            or self._outer._walk_step != LISTING,
        )
        self._iterators.add(spans)
        return spans

    def _reopen(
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
        with self._idle_lock:
            walk, self._idle = self._idle, None
        if walk is not None and (walk.nest is not nest or walk.next_index > place):
            walk.close()
            walk = None
        if walk is None:
            # The walk owns ``data`` now, as the branch below does by closing it:
            # ``open_member`` cannot close what the walk still reads.
            spans = _closing_data(
                self._spans(
                    backend_cls, data, fmt, first=nest.first, muted=True, repeat=True
                ),
                data,
            )
            self._iterators.add(spans)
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
                    with self._outer._diagnostics_collector.muted():
                        span.data.close()
        except BaseException:
            walk.close()
            raise
        found = span.data
        if found is None:
            self._park(walk)
            return iter((span._replace(data=io.BytesIO(b"")),))
        if isinstance(found, NestedData):
            # What the inner reader attaches while the data is read reaches the
            # member the caller holds.
            found.attach_to(listed)
        # Once closed, the inner archive's walk is free for the next member.
        stream = CloseAlsoStream(
            cast(BinaryIO, found), functools.partial(self._park, walk)
        )
        return iter((span._replace(data=stream),))

    def _park(self, walk: _NestWalk) -> None:
        """Keep ``walk`` for the next reopen, now that its member's data is closed."""
        with self._idle_lock:
            if self._idle is None and self._outer._reader_open:
                self._idle = walk
                return
        walk.close()

    def _spans(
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
        reports while it reads its headers, for a reopen (``_reopen``).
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
        """:meth:`_spans`, once ``data`` is the stream the inner reader
        reads."""
        collector = self._outer._diagnostics_collector
        quiet = collector.muted if muted else nullcontext
        # The decoder that gives ``data`` may not have read its header yet (an xz,
        # zstd or LZMA Alone member from ``ReaderContext.decompress``): the first
        # byte makes it declare its working set, so the inner cap counts it.
        seekable = isinstance(data, _TakenView)
        with collector.member_ids_from(first), quiet():
            head = data.read(1) or b""
            if seekable:
                data.seek(0)
        config = self._config()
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
                OpenRequest(
                    source=source,
                    format=fmt,
                    streaming=not seekable,
                    config=config,
                    archive_name=self._outer._archive_name,
                    collector=collector,
                    outer=self._outer,
                    salvage=SalvageRequest(
                        requested=self._outer._salvage_mode.requested,
                        supported=backend_cls.SUPPORTS_SALVAGE,
                        repeat=repeat,
                    ),
                )
            )
        # The inner archive's reader and packages are listed in the outer reader's
        # ``backends_used``, which is the only one the caller holds.
        reader._usage.report_backends_to(self._outer._usage)
        random_access = (
            OpenNest(reader, data, collector, first)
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
                outer = outer_copy(member)
                if nest is not None:
                    self._unlisted[id(outer)] = (outer, nest, place)
                place += 1
                yield MemberSpan(
                    outer,
                    data=None
                    if stream is None
                    else NestedData(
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

    def _config(self) -> ArchiveyConfig:
        """The configuration of a reader inside this one: this one's, with
        ``max_decoder_memory`` less the largest working set a decoder of this archive
        has declared so far (``_spans`` reads the inner archive's first byte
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
        config = self._outer._config
        limits = config.decoder_limits
        cap = limits.max_decoder_memory
        held = self._outer._usage.snapshot().decoder_memory
        if cap is None or not held:
            return config
        return replace(
            config,
            decoder_limits=replace(limits, max_decoder_memory=max(cap - held, 0)),
        )
