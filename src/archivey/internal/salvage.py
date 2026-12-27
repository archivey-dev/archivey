"""Salvage mode (``ArchiveyConfig(salvage=...)``): the per-reader state and the
forward header search every salvaging format shares.

Where damage stops a format's member walk, a reader in salvage mode searches forward
for the next header that passes the format's own checks, lists the member it finds
there, and walks on. This module owns the parts that do not depend on the format:

- :func:`requesting_salvage` / :func:`take_salvage_request` carry the caller's flag
  from the opener to the reader the opener builds, as :mod:`~archivey.internal.nesting`
  carries ``parent=``, so no backend's ``open_read`` takes another argument.
- :class:`SalvageState`, one per reader: whether the reader salvages, its
  :class:`~archivey.config.SalvageLimits`, the search budget and the position each layer's
  search has reached, and the ``ARCHIVE_REGION_SKIPPED`` records with their cap.
- :func:`search_forward`, the search itself. A format gives it a
  :class:`HeaderSearch`: a ``find_header(window, start, stop)`` function that is pure
  on bytes and examines only candidate starts before ``stop``, the step between
  candidate positions, and the longest header it needs.

The search reads the layer in windows, examines each candidate position at most
once per layer (its position only moves forward), and counts what it examines
against ``SalvageLimits.max_search_bytes``. Salvage is add-only: a format starts a
search only where its normal walk stopped on damage, so every member the default
lists comes first and unchanged.
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import ArchiveyError, CorruptionError, _set_message
from archivey.internal.bomb_tracker import AlwaysStopResourceLimitError
from archivey.internal.diagnostic_contexts import (
    RegionSkippedContext,
    SalvageScanContext,
    SalvageUnavailableContext,
)
from archivey.internal.logs import backends as logger
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import from_source_callback

if TYPE_CHECKING:
    from archivey.config import SalvageLimits
    from archivey.formats import ForwardStream, ReaderContext
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.salvage_segments import SalvageSegments
    from archivey.types import ArchiveMember

# Bytes one window of the search holds beyond the overlap. 1 MiB keeps a read large
# enough to be cheap on a file and on a range-request source, and small enough to hold.
WINDOW_SIZE = 1 << 20
# The first window of each search call; each later one doubles, up to WINDOW_SIZE. A
# walk that lists a found member it cannot confirm searches again just after it, and
# the next header is often close: a search that started with a full window would
# read, and on a decoded layer decode and charge, a megabyte for each such restart.
FIRST_WINDOW_SIZE = 4 << 10

# The layer name of the archive's own bytes, as opposed to a codec's decoded stream.
ARCHIVE_LAYER = "archive"

_local = threading.local()


@dataclass(frozen=True)
class SalvageRequest:
    """What the opener of a reader says about salvage: whether the caller asked for
    it, whether the backend that builds the reader has a salvage search
    (``ReadBackend.SUPPORTS_SALVAGE``), whether the archive's start may be lost, and
    whether the reader reads again what an earlier reader of the same archive
    reported. ``lost_start`` is set when the format came from ``format=`` or the
    source name's extension, not from the archive's own bytes (decision 9 of
    ``openspec/changes/archive/2026-12-06-salvage-mode/design.md``).
    ``repeat`` marks an inner archive built again by a walk started over to reach
    member data: a repeat reader salvages as the first one did, and records none of
    the salvage codes, since the first one recorded them."""

    requested: bool = False
    supported: bool = False
    lost_start: bool = False
    repeat: bool = False


_NO_REQUEST = SalvageRequest()


@contextmanager
def requesting_salvage(
    requested: bool,
    *,
    supported: bool,
    lost_start: bool = False,
    repeat: bool = False,
) -> Generator[None]:
    """Let the next reader built on this thread take this salvage request.

    ``open_archive`` wraps the backend's ``open_read`` in it with whether the effective
    config turns salvage on (``ArchiveyConfig.salvage``), and
    ``ReaderContext.open_nested`` wraps the inner reader's build with the outer reader's
    request, so an archive archivey opens inside another salvages when the outer one was
    asked to. The first reader built in the block takes the request
    (:func:`take_salvage_request`); one a password provider or a diagnostic callback
    opens later in the same open does not. ``lost_start`` is
    :attr:`SalvageRequest.lost_start`; it counts only with ``requested``. ``repeat``
    marks a reader that reads again what an earlier one reported
    (:class:`SalvageRequest`).
    """
    before = getattr(_local, "request", _NO_REQUEST)
    _local.request = SalvageRequest(
        requested=requested,
        supported=supported,
        lost_start=requested and lost_start,
        repeat=repeat,
    )
    try:
        yield
    finally:
        _local.request = before


def take_salvage_request() -> SalvageRequest:
    """The salvage request of the reader built now, consumed so no later reader
    takes it. A reader built outside :func:`requesting_salvage` gets no request."""
    request: SalvageRequest = getattr(_local, "request", _NO_REQUEST)
    _local.request = _NO_REQUEST
    return request


@dataclass(frozen=True)
class HeaderSearch:
    """What a format gives :func:`search_forward`.

    ``find_header(window, start, stop)`` returns the index in ``window`` of the first
    candidate position at or after ``start`` and before ``stop`` where a header
    passes the format's own checks, or ``None``. It is pure on the bytes it is given.
    ``window[start]`` is always at a candidate position, so the candidate positions
    are ``start``, ``start + step``, ``start + 2 * step`` and so on, up to ``stop``;
    a ``find_header`` that returns any other index is a bug, and the search raises
    ``AssertionError``. The bytes before ``start`` are ones an earlier search of the
    layer read and examined: the window may hold them, so that successive searches
    reuse one window (:class:`SearchLookahead`), and they are not examined again. A
    ``find_header`` may keep what it learned about a window for its next call on the
    same window object. It examines no candidate position at or after ``stop``: the
    search gives those to a later window, or the budget does not pay for them. The
    window holds ``max_header_size - 1`` bytes past ``stop`` where the layer has
    them, so each candidate before ``stop`` can be checked whole. A header that does
    not fit in the window does not pass: the layer ends inside it.

    ``step`` is the distance between candidate positions: 512 for TAR, 4 or 1 for
    CPIO, 2 for ar. Candidate positions are counted from the ``base`` given to
    :func:`search_forward`, such as the archive's start.

    ``max_header_size`` is the most bytes ``find_header`` reads from a candidate
    position to decide, at least ``step``. The windows overlap by one byte less, so a
    header that straddles a window's end is found once, in the window where it fits.

    ``unaligned``, for a step above 1, is the same search at every byte: what a walk
    over a later segment of a damaged compressed stream runs where the step's phase is
    not proven, since the bytes lost before the segment have no known size
    (``internal.salvage_segments``), and what a look at a hinted offset runs over the
    bytes before it. ``None`` means the format has no such search, and such a segment is
    searched at the step from its first byte. A layer whose codec can hand out a wrong
    count of bytes before its check fails runs it too
    (``salvage_segments.counts_exactly``).

    ``find_header_at``, when given, is called in place of ``find_header``, with the
    offset of ``window[0]`` in the layer as a fourth argument: a search at every byte
    that looks for some headers only at their step (TAR's v7 headers, which have no
    magic).

    ``next_header``, when given, takes a header the search accepts and returns how far
    after its start the next header starts, by the sizes it states; ``None`` when they
    do not read. Two headers in a row confirm where a segment of a damaged compressed
    stream starts (``SalvageSegments.confirm_hint``). ``end_mark``: what may stand there
    in place of the next header, at the archive's end.
    """

    find_header: Callable[[bytes, int, int], int | None]
    step: int
    max_header_size: int
    unaligned: HeaderSearch | None = None
    find_header_at: Callable[[bytes, int, int, int], int | None] | None = None
    next_header: Callable[[bytes], int | None] | None = None
    end_mark: bytes | None = None

    def __post_init__(self) -> None:
        # A header at least as long as the step keeps every window's next position
        # inside the bytes already read, so the reads stay contiguous.
        if not 1 <= self.step <= self.max_header_size:
            raise AssertionError(
                f"HeaderSearch needs 1 <= step <= max_header_size, got "
                f"step={self.step} and max_header_size={self.max_header_size}"
            )


@dataclass(frozen=True)
class SearchResult:
    """How one :func:`search_forward` ended.

    ``found`` is where the header found starts in the layer, or ``None``. With
    ``None``, ``limit_reached`` says why: ``False`` when no header passes before the
    layer's end, ``True`` when ``SalvageLimits.max_search_bytes`` stopped the search.
    Once the limit is reached, every later search of the reader returns at once with
    ``limit_reached=True``, and the format lists nothing more.
    """

    found: int | None
    limit_reached: bool = False


class SearchLookahead:
    """The bytes one search of a layer read past the header it found, kept for the
    layer's next search (:func:`search_forward`).

    A walk that lists the header found and meets damage again a few bytes later
    starts its next search inside these bytes, so that search reads only what lies
    past them. Without it, each search reads a whole window again, and a layer with
    damage every few bytes is read about ``window_size / spacing`` times over. One
    object serves one layer of one source: ``data`` are the layer's bytes from
    ``base``, and ``at_end`` says the layer ends after them.
    """

    __slots__ = ("at_end", "base", "data")

    def __init__(self) -> None:
        self.base = 0
        self.data = b""
        self.at_end = False


class SalvageState:
    """One reader's salvage mode: whether it salvages, its limits, the search budget,
    each layer's search position and the ``ARCHIVE_REGION_SKIPPED`` records.

    ``requested`` is whether the reader was asked to salvage; ``enabled`` is whether it
    salvages, which also needs its backend to have a salvage search. A reader asks
    ``enabled`` before it searches, and reads ``limits`` for the caps. ``lost_start``
    says the format came from ``format=`` or the name's extension, so the archive's
    first header may be lost (decision 9 of
    ``openspec/changes/archive/2026-12-06-salvage-mode/design.md``), for a format whose
    search depends on it: a RAR reader whose first header does not parse, and a CPIO or
    ar reader with no magic at offset 0, searches for one from the start (TAR's search
    does not depend on it).

    A format calls :func:`search_forward` with this state, and :meth:`finish` when its
    walk ends, which records the ``report_limit`` record if any range went
    unreported. The budget, the records and the layer positions are the listing
    walk's: only that walk charges and records. A listing walk started over after a
    failure calls :meth:`restart` first. Any other walk from the start, such as one
    a random-access reader runs to reach a member's data, possibly while the listing
    walk runs, searches with a :class:`QuietSalvageState` of its own, so it leaves
    this state as it is.

    ``repeat`` is ``True`` on a :class:`QuietSalvageState`: a reader built with one
    reads again what an earlier reader reported, and so does every reader it opens
    inside itself (``SalvageRequest.repeat``).
    """

    repeat = False

    def __init__(
        self,
        *,
        requested: bool,
        enabled: bool,
        limits: SalvageLimits,
        collector: DiagnosticCollector,
        archive_name: str | None,
        format_name: str,
        lost_start: bool = False,
    ) -> None:
        self.requested = requested
        self.enabled = enabled
        # Whether the reader starts with a search from offset 0 when its first
        # header fails there (``SalvageRequest.lost_start``).
        self.lost_start = enabled and lost_start
        self.limits = limits
        self._collector = collector
        self._archive_name = archive_name
        self._format_name = format_name
        self.restart()

    def restart(self) -> None:
        """Forget every search, for a listing walk that starts over from the
        archive's start after a failure: the walk then searches, charges the budget
        and records again from zero, as the first listing walk did.

        A walk that starts over only to reach a member's data, beside a listing that
        stays, does not call this: it searches with a :class:`QuietSalvageState` of
        its own, which finds the same members, charges nothing to this state and
        records nothing.

        Records :meth:`hold` kept back are dropped: they describe the walk that is
        forgotten. A state that holds goes on holding, for the walk that starts
        over."""
        # Records held back for a walk that may start over (``hold``), or ``None``.
        holding = getattr(self, "_held", None) is not None
        self._held: list[tuple[RegionSkippedContext, str]] | None = (
            [] if holding else None
        )
        # Bytes the searches have examined, all layers together.
        self.searched_bytes = 0
        # For stream segments' bound on the work of trials that fail
        # (``codecs.segments``): the bytes their finder examined, and the work.
        self.segment_scanned = 0
        self.trial_work = 0
        # Per layer and volume, what a codec read of its input's structure (the xz
        # index), kept across that layer's segment searches (``codecs.segments``).
        self.structures: dict[tuple[str, int | None], dict[str, Any]] = {}
        # Set once max_search_bytes stops a search; every later search stops at once.
        self.limit_reached = False
        # Where that search stopped: nothing at or after it is listed. A search in a
        # later stream segment counts it from that segment's first byte, and names
        # the segment.
        self.limit_at: int | None = None
        self.limit_segment: int | None = None
        # Per layer, per volume of a set and per segment of a damaged stream, the
        # first candidate position no search has examined yet.
        self._positions: dict[tuple[str, int | None, int | None], int] = {}
        # ARCHIVE_REGION_SKIPPED records made, and the ranges past the cap: their
        # count and where the first of them starts.
        self._reported_regions = 0
        self._unreported_regions = 0
        # The first range past the cap: layer, offset, volume, segment, and whether
        # the offset counts from the decoded stream's start.
        self._first_unreported: tuple[str, int, int | None, int | None, bool] | None = (
            None
        )
        self._finished = False

    def position(
        self,
        layer: str = ARCHIVE_LAYER,
        volume_index: int | None = None,
        segment: int | None = None,
    ) -> int:
        """The first position in ``layer`` that no search has examined yet (``0``
        when none has searched it). In a multi-volume set each volume is its own
        offset space, so ``volume_index`` names which one; so is each segment of a
        decoded layer that a damaged stream splits (``segment``, ``None`` for a layer
        without segments)."""
        return self._positions.get((layer, volume_index, segment), 0)

    @contextmanager
    def revisiting(
        self,
        layer: str,
        start: int,
        stop: int,
        volume_index: int | None = None,
        segment: int | None = None,
    ) -> Generator[None]:
        """Let the searches in the block examine ``layer`` from ``start``, below its
        position, up to ``stop``: a range an earlier search stepped over without
        examining it, such as the data of a member whose size a first pass trusted
        (TAR's second pass). Each search in the block takes ``end=stop``, so no byte
        is examined twice. The layer's position is the larger of the two after it.
        ``stop`` may be past the position when the search that stepped over the
        range examined nothing after it (the layer ended first)."""
        key = (layer, volume_index, segment)
        saved = self.position(*key)
        if start > stop:
            raise AssertionError(f"the {layer} range {start}..{stop} is empty")
        self._positions[key] = start
        try:
            yield
        finally:
            self._positions[key] = max(saved, self.position(*key))

    def remaining_bytes(self) -> int | None:
        """Bytes the searches may still examine, or ``None`` for no cap."""
        cap = self.limits.max_search_bytes
        return None if cap is None else max(0, cap - self.searched_bytes)

    def spend(self, count: int) -> int:
        """Count up to ``count`` bytes as examined, within the budget, without moving
        any layer's position, and return how many: for a check that examines bytes as
        the search would where no search will (TAR's second-pass look through a found
        member's data, ``TarWalker.salvage_confirms``)."""
        left = self.remaining_bytes()
        if left is not None:
            count = min(count, left)
        self.searched_bytes += count
        return count

    def _examined(
        self,
        layer: str,
        start: int,
        stop: int,
        volume_index: int | None = None,
        segment: int | None = None,
    ) -> None:
        """Count the bytes from ``start`` to ``stop`` as examined, and move the
        layer's position to ``stop``. The position never moves back: a byte behind it
        was examined already, and examining it again would count it twice."""
        before = self.position(layer, volume_index, segment)
        if stop < before or stop < start:
            raise AssertionError(
                f"the {layer} search position would move back, from {before} to {stop}"
            )
        self.searched_bytes += stop - start
        self._positions[layer, volume_index, segment] = stop

    def record_region(
        self,
        *,
        layer: str,
        offset: int,
        length: int | None,
        volume_index: int | None = None,
        segment: int | None = None,
        decoded_offset_known: bool = True,
        undecodable: str | None = None,
    ) -> None:
        """Record one ``ARCHIVE_REGION_SKIPPED``, within ``max_reported_regions``: with
        ``reason="no_header"`` for a range a header search stepped over, or, when
        ``undecodable`` names the codec's unit (``"bzip2 block"``), with
        ``reason="undecodable"`` for compressed bytes from a unit that failed to the
        next one that passes (:mod:`~archivey.internal.streams.codecs.segments`). A
        range past the cap is counted for :meth:`finish` instead."""
        if self._reported_regions >= self.limits.max_reported_regions:
            if self._first_unreported is None:
                self._first_unreported = (
                    layer,
                    offset,
                    volume_index,
                    segment,
                    decoded_offset_known,
                )
            self._unreported_regions += 1
            return
        self._reported_regions += 1
        if undecodable is not None:
            why = f"no {undecodable} in it passes its check"
        else:
            why = "no header passes the format's checks in it"
        self._record(
            RegionSkippedContext(
                archive_name=self._archive_name,
                format=self._format_name,
                layer=layer,
                offset=offset,
                length=length,
                reason="no_header" if undecodable is None else "undecodable",
                volume_index=volume_index,
                segment=segment,
                decoded_offset_known=decoded_offset_known,
            ),
            f"Salvage skipped {length} {'byte' if length == 1 else 'bytes'} at offset "
            f"{offset}{_in_layer(layer, volume_index, segment)} of the "
            f"{self._format_name} archive: {why}.",
        )

    def record_search_limit(
        self,
        *,
        layer: str,
        started_at: int,
        examined_from: int,
        stopped_at: int,
        volume_index: int | None = None,
        segment: int | None = None,
        decoded_offset_known: bool = True,
        cause: str | None = None,
    ) -> None:
        """Record the ``ARCHIVE_REGION_SKIPPED`` with ``reason="search_limit"`` for a
        search that started at ``started_at`` and that ``max_search_bytes`` stopped at
        ``stopped_at``, having examined the bytes from ``examined_from``. ``cause``
        names another bound that stopped it, in place of ``max_search_bytes``. It is
        made whatever the count of records, as ``report_limit`` is: it says why the
        listing stops. ``limit_at`` keeps ``stopped_at``: a format that found members
        past it before (TAR's first pass) lists none of them. ``limit_segment`` keeps
        ``segment``, the stream segment whose offsets ``limit_at`` counts in."""
        self.limit_at = stopped_at
        self.limit_segment = segment
        if stopped_at > examined_from:
            stop = f"stopped at offset {stopped_at}, after the bytes it examined"
        else:
            stop = "stopped before examining a byte"
        searched = "" if layer == ARCHIVE_LAYER else f"the {layer} stream of "
        why = cause or (
            f"SalvageLimits.max_search_bytes ({self.limits.max_search_bytes}) ran out"
        )
        self._record(
            RegionSkippedContext(
                archive_name=self._archive_name,
                format=self._format_name,
                layer=layer,
                offset=started_at,
                length=None,
                reason="search_limit",
                volume_index=volume_index,
                segment=segment,
                decoded_offset_known=decoded_offset_known,
            ),
            f"Salvage stopped searching {searched}the {self._format_name} "
            f"archive: {why}. The search started at offset "
            f"{started_at}{_in_volume(volume_index)}{_in_segment(segment)} and {stop}; "
            "nothing after it is "
            "listed.",
        )

    def finish(self) -> None:
        """Record the ``report_limit`` record when ranges went past
        ``max_reported_regions``. Once per walk; later calls do nothing."""
        if self._finished:
            return
        self._finished = True
        if self._first_unreported is None:
            return
        layer, offset, volume_index, segment, decoded_offset_known = (
            self._first_unreported
        )
        count = self._unreported_regions
        ranges = "range" if count == 1 else "ranges"
        self._record(
            RegionSkippedContext(
                archive_name=self._archive_name,
                format=self._format_name,
                layer=layer,
                offset=offset,
                length=None,
                reason="report_limit",
                volume_index=volume_index,
                segment=segment,
                decoded_offset_known=decoded_offset_known,
            ),
            f"Salvage skipped {count} more {ranges} of the {self._format_name} "
            f"archive, from offset {offset}{_in_layer(layer, volume_index, segment)}, "
            "that are "
            f"not reported one by one: SalvageLimits.max_reported_regions is "
            f"{self.limits.max_reported_regions}.",
        )

    def hold(self) -> None:
        """Keep the records the walks make from now on, for a walk that may start
        over (:meth:`restart` drops them) or stand (:meth:`release` records them).
        A reader holds over every walk its open may start over: a retry with a
        password, a file read again as a later volume."""
        self._held = []

    def release(self) -> None:
        """Record what :meth:`hold` kept back, and stop holding."""
        held, self._held = self._held, None
        for context, message in held or ():
            self._emit(context, message)

    def _record(self, context: RegionSkippedContext, message: str) -> None:
        if self._held is not None:
            self._held.append((context, message))
        else:
            self._emit(context, message)

    def _emit(self, context: RegionSkippedContext, message: str) -> None:
        self._collector.emit(
            code=DiagnosticCode.ARCHIVE_REGION_SKIPPED,
            message=message,
            context=context,
            logger=logger,
        )


def _in_layer(
    layer: str, volume_index: int | None = None, segment: int | None = None
) -> str:
    stream = "" if layer == ARCHIVE_LAYER else f" of its {layer} stream"
    return stream + _in_segment(segment) + _in_volume(volume_index)


def _in_segment(segment: int | None) -> str:
    return "" if segment is None else f" in segment {segment}"


def _in_volume(volume_index: int | None) -> str:
    return "" if volume_index is None else f" in volume {volume_index + 1}"


# ``SalvageUnavailableContext.reason``.
SalvageUnavailableReason = Literal["no_salvage_search", "forward_only_reader"]

_UNAVAILABLE_CAUSES: dict[SalvageUnavailableReason, str] = {
    "no_salvage_search": "archivey has no salvage search for this format",
    "forward_only_reader": (
        "this format's salvage search cannot run on an archive inside another one, "
        "which archivey reads forward only"
    ),
}


def emit_salvage_unavailable(
    collector: DiagnosticCollector,
    *,
    archive_name: str | None,
    format_name: str,
    reason: SalvageUnavailableReason = "no_salvage_search",
) -> None:
    """Record ``SALVAGE_UNAVAILABLE`` for a reader asked to salvage whose format's
    search cannot run: ``"no_salvage_search"`` when the format has none,
    ``"forward_only_reader"`` when it cannot run on this forward-only reader."""
    collector.emit(
        code=DiagnosticCode.SALVAGE_UNAVAILABLE,
        message=(
            f"Salvage mode has no effect on {format_name}: "
            f"{_UNAVAILABLE_CAUSES[reason]}, so the archive is read as it is "
            "without it."
        ),
        context=SalvageUnavailableContext(
            archive_name=archive_name, format=format_name, reason=reason
        ),
        logger=logger,
    )


class PaidBytes(Protocol):
    """Bytes of a layer that a search counted already (``search_forward``'s
    ``paid``)."""

    def unpaid(self, low: int, high: int) -> int:
        """How many bytes from ``low`` to ``high`` no search counted yet."""
        ...

    def reach(self, low: int, budget: int) -> int:
        """The offset up to which ``budget`` pays for the bytes from ``low``: the
        bytes counted already are free."""
        ...


@dataclass(frozen=True)
class PaidRange:
    """One range of a layer, from ``low`` to ``high``, whose bytes a check counted
    already: the :class:`PaidBytes` of the search that goes on from a header the
    check found there (TAR's second-pass look)."""

    low: int
    high: int

    def unpaid(self, low: int, high: int) -> int:
        overlap = max(0, min(high, self.high) - max(low, self.low))
        return high - low - overlap

    def reach(self, low: int, budget: int) -> int:
        at = low
        if at < self.low:
            step = min(budget, self.low - at)
            at += step
            budget -= step
            if at < self.low:
                return at
        at = max(at, self.high)
        return at + budget


def search_forward(
    state: SalvageState,
    read_at: Callable[[int, int], bytes],
    search: HeaderSearch,
    *,
    start: int,
    end: int | None = None,
    base: int = 0,
    layer: str = ARCHIVE_LAYER,
    window_size: int = WINDOW_SIZE,
    first_window_size: int = FIRST_WINDOW_SIZE,
    volume_index: int | None = None,
    segment: int | None = None,
    decoded_offset_known: bool = True,
    accept: Callable[[int], bool] | None = None,
    lookahead: SearchLookahead | None = None,
    paid: PaidBytes | None = None,
) -> SearchResult:
    """Search ``layer`` forward from ``start`` for the next header that passes.

    ``read_at(offset, size)`` returns the layer's bytes from ``offset``: ``size`` of
    them, or fewer only where the layer ends. Within one call the search reads
    forward, each read starting where the one before ended, so a decoded stream can
    serve it without seeking back. ``end``, when known, is where the layer ends; the
    search reads nothing at or past it, and an ``end`` before ``start`` or before the
    layer's search position is a bug (``AssertionError``): a format whose start comes
    from a size the archive gives clamps it to ``end`` first. Under a budget the search
    reads no further than the last header the budget lets it reach (one byte more
    when ``end`` is not known and the budget pays for every byte read, to see
    whether the layer ends there), and with no budget left it reads nothing.

    The first window holds ``first_window_size`` bytes (``window_size`` when that is
    smaller), and each later one twice the one before, up to ``window_size``: a call
    reads about twice the bytes up to the header it finds, plus one header, not a
    full window, so a search started again just after a header costs what it reads.

    The candidate positions are ``base + k * search.step``. The search starts at the
    first one at or after ``start``, or at the first one this layer's earlier
    searches have not examined, whichever is later: no position is examined twice in
    a layer. Each position examined counts ``search.step`` bytes (fewer at the
    layer's end) against ``SalvageLimits.max_search_bytes``.

    It records ``ARCHIVE_REGION_SKIPPED`` for the range it stepped over: up to the
    header it found, or to the layer's end, or, when the limit stops it, one
    ``"search_limit"`` record with no length. A format that lists the found member
    and finds it unconfirmed searches again from the next candidate position after
    it; one that walks on from the member searches again only at the next damage.

    ``volume_index`` names the volume of a multi-volume set the layer is in, and
    ``segment`` the segment of a decoded layer a damaged stream splits: each has its
    own positions, and the records name it, with ``decoded_offset_known`` (whether
    the segment's offsets count from the decoded stream's start, as in
    ``RegionSkippedContext``). ``accept(offset)``, when
    given, is asked about each header found: ``False`` passes it over without ending
    the range, so one record covers the bytes on both sides of it, as for a copy of
    a header that is not a member (the search counts the position examined and goes
    on from the next one).

    ``lookahead``, when given, keeps the bytes this search read past the header it
    found, and a later search of the same layer that starts inside them reads only
    what lies after them (:class:`SearchLookahead`). Each byte of a layer is then read
    a bounded number of times, however close together its damage is.

    ``paid``, when given, names bytes of the layer another search counted already: the
    search examines them without counting them, and the budget reaches past them (7z's
    tail searches). A byte counts as paid only where the search examines it, so the
    bytes it examines and counts stay within the budget.
    """
    if not state.enabled:
        raise AssertionError("search_forward called on a reader that does not salvage")

    def afford(at: int) -> int | None:
        """How many bytes from ``at`` the budget lets the search examine."""
        left = state.remaining_bytes()
        if left is None or paid is None:
            return left
        return paid.reach(at, left) - at

    def count_examined(low: int, high: int) -> None:
        state._examined(layer, low, high, volume_index, segment)
        if paid is not None:
            state.searched_bytes -= high - low - paid.unpaid(low, high)

    if start < base:
        raise AssertionError(f"search start {start} is before the base {base}")
    if end is not None and (
        end < start or end < state.position(layer, volume_index, segment)
    ):
        raise AssertionError(
            f"search end {end} is before the start {start} or before the "
            f"{layer} search position {state.position(layer, volume_index, segment)}"
        )
    if state.limit_reached:
        return SearchResult(found=None, limit_reached=True)
    step = search.step
    region_start = max(start, state.position(layer, volume_index, segment))
    if end is not None and region_start >= end:
        # An empty range: nothing to examine or record, and the position stays.
        return SearchResult(found=None)
    # The first candidate position at or after region_start.
    pos = base + -(-(region_start - base) // step) * step
    if end is not None and pos >= end:
        # No candidate position is left before the end: nothing to examine.
        state._examined(layer, end, end, volume_index, segment)
        _record_no_header(
            state, layer, region_start, end, volume_index, segment, decoded_offset_known
        )
        return SearchResult(found=None)
    examined_from = pos
    remaining = afford(pos)
    if remaining == 0:
        # Stop before reading: a read could only fetch bytes nobody may examine.
        state.limit_reached = True
        state.record_search_limit(
            layer=layer,
            started_at=region_start,
            examined_from=pos,
            stopped_at=pos,
            volume_index=volume_index,
            segment=segment,
            decoded_offset_known=decoded_offset_known,
        )
        return SearchResult(found=None, limit_reached=True)
    if end is None and pos > region_start:
        # The bytes before the first candidate position are not examined, but only
        # a read shows whether the layer has them: a layer that ends among them
        # skips only what it holds.
        gap = read_at(region_start, pos - region_start)
        if len(gap) < pos - region_start:
            layer_end = region_start + len(gap)
            state._examined(layer, layer_end, layer_end, volume_index, segment)
            _record_no_header(
                state,
                layer,
                region_start,
                layer_end,
                volume_index,
                segment,
                decoded_offset_known,
            )
            return SearchResult(found=None)
    # With a budget, no read goes past the last header the budget lets the search
    # reach: the bytes it may examine, plus the rest of a header that starts there.
    read_limit = (
        None if remaining is None else pos + remaining + search.max_header_size - 1
    )

    window = min(first_window_size, window_size)
    span = window + search.max_header_size - 1
    # The bytes read so far: ``buf`` holds the layer's bytes from ``buf_base``, and
    # ``buf_end`` is the layer offset after them. A lookahead from the layer's last
    # search that holds ``pos`` is reused, so its bytes are not read again.
    buf = b""
    buf_base = pos
    at_end = False
    if (
        lookahead is not None
        and lookahead.base <= pos <= lookahead.base + len(lookahead.data)
        and (end is None or lookahead.base + len(lookahead.data) <= end)
    ):
        buf = lookahead.data
        buf_base = lookahead.base
        at_end = lookahead.at_end
    buf_end = buf_base + len(buf)

    def find(window: bytes, start: int, stop: int) -> int | None:
        if search.find_header_at is not None:
            return search.find_header_at(window, start, stop, buf_base)
        return search.find_header(window, start, stop)

    def keep(result: SearchResult) -> SearchResult:
        if lookahead is not None:
            lookahead.base, lookahead.data, lookahead.at_end = buf_base, buf, at_end
        return result

    while True:
        # Read only when no position is left to examine in the bytes held: a search
        # that starts in a lookahead examines those first.
        if not at_end and buf_end - pos < search.max_header_size:
            want = span - (buf_end - pos)
            if end is not None:
                want = min(want, end - buf_end)
            if read_limit is not None:
                want = min(want, read_limit - buf_end)
            if want > 0:
                chunk = read_at(buf_end, want)
                # The bytes before ``pos`` were examined: drop them.
                buf = buf[pos - buf_base :] + chunk
                buf_base = pos
                buf_end += len(chunk)
                if len(chunk) < want or (end is not None and buf_end >= end):
                    at_end = True
            elif end is not None and buf_end >= end:
                at_end = True

        remaining = afford(pos)
        last, budget_bound = _last_position(
            pos, buf_end, at_end, remaining, step, search.max_header_size
        )
        if (
            budget_bound
            and end is None
            and not at_end
            and remaining is not None
            and buf_end - pos <= remaining
        ):
            # The budget pays for every byte read, and with no ``end`` only a read
            # shows whether the layer ends here. If it does, the budget is no limit.
            probe = read_at(buf_end, 1)
            if probe:
                buf += probe
                buf_end += len(probe)
            else:
                at_end = True
            last, budget_bound = _last_position(
                pos, buf_end, at_end, remaining, step, search.max_header_size
            )

        if last >= pos:
            # The candidate positions this window may examine are those from
            # ``first`` and before ``stop``; the window keeps the bytes a header at
            # the last one needs, and no more.
            first = pos - buf_base
            stop = last - buf_base + 1
            limit = stop - 1 + search.max_header_size
            examined = buf if limit >= len(buf) else buf[:limit]
            found = find(examined, first, stop)
            while found is not None:
                if found < first or (found - first) % step or found >= stop:
                    raise AssertionError(
                        f"find_header returned {found}, which is not a candidate "
                        f"position ({first} plus a multiple of {step}, before "
                        f"{stop})"
                    )
                header_at = buf_base + found
                if accept is not None and not accept(header_at):
                    # Passed over inside the same range: look on from the next
                    # position in the bytes already read.
                    found = find(examined, found + step, stop)
                    continue
                after = header_at + step
                count_examined(pos, min(after, buf_end) if at_end else after)
                if header_at > region_start:
                    state.record_region(
                        layer=layer,
                        offset=region_start,
                        length=header_at - region_start,
                        volume_index=volume_index,
                        segment=segment,
                        decoded_offset_known=decoded_offset_known,
                    )
                return keep(SearchResult(found=header_at))
            # The last candidate position examined, then the first one after it.
            examined_last = pos + (last - pos) // step * step
            next_pos = examined_last + step
            if at_end and not budget_bound:
                next_pos = min(next_pos, buf_end)
            count_examined(pos, next_pos)
            pos = next_pos
            if window < window_size:
                window = min(window * 2, window_size)
                span = window + search.max_header_size - 1

        if at_end and pos >= buf_end and not budget_bound:
            # The layer ends here, so no later search of it has anything to examine,
            # even when this one examined no candidate position.
            state._examined(layer, buf_end, buf_end, volume_index, segment)
            _record_no_header(
                state,
                layer,
                region_start,
                buf_end,
                volume_index,
                segment,
                decoded_offset_known,
            )
            return keep(SearchResult(found=None))
        if budget_bound:
            state.limit_reached = True
            state.record_search_limit(
                layer=layer,
                started_at=region_start,
                examined_from=examined_from,
                stopped_at=pos,
                volume_index=volume_index,
                segment=segment,
                decoded_offset_known=decoded_offset_known,
            )
            return keep(SearchResult(found=None, limit_reached=True))


def _last_position(
    pos: int,
    buf_end: int,
    at_end: bool,
    remaining: int | None,
    step: int,
    max_header_size: int,
) -> tuple[int, bool]:
    """The last position this window may examine, and whether the budget set it."""
    # At the layer's end every position before it is examined; a header that does
    # not fit there fails find_header's own check.
    last = buf_end - 1 if at_end else buf_end - max_header_size
    # A position costs ``step`` bytes, or what is left of the layer at its end, so
    # the rest of a layer that has ended costs what is left of it.
    if remaining is None or (at_end and buf_end - pos <= remaining):
        return last, False
    last_affordable = pos + (remaining // step - 1) * step
    # Below ``pos`` when the budget cannot pay for one more position.
    if last_affordable < last or last_affordable < pos:
        return min(last, last_affordable), True
    return last, False


def _record_no_header(
    state: SalvageState,
    layer: str,
    region_start: int,
    layer_end: int,
    volume_index: int | None = None,
    segment: int | None = None,
    decoded_offset_known: bool = True,
) -> None:
    if layer_end > region_start:
        state.record_region(
            layer=layer,
            offset=region_start,
            length=layer_end - region_start,
            volume_index=volume_index,
            segment=segment,
            decoded_offset_known=decoded_offset_known,
        )


def noting_search_limit(state: SalvageState, error: ArchiveyError) -> ArchiveyError:
    """The damage error that ends a salvage pass: ``error`` itself, or, when
    ``SalvageLimits.max_search_bytes`` stopped a search, a copy of it whose message
    says so."""
    if not state.limit_reached:
        return error
    noted = copy.copy(error)
    raw = (
        f"{error.raw_message}; salvage stopped there: SalvageLimits.max_search_bytes "
        f"({state.limits.max_search_bytes}) stopped the search"
    )
    _set_message(noted, raw)
    return noted


class QuietSalvageState(SalvageState):
    """The salvage state of a walk started over to reach member data: it searches as
    the listing walk did, so it finds the same members, and records nothing, since
    the listing walk recorded it all."""

    repeat = True

    @override
    def _emit(self, context: RegionSkippedContext, message: str) -> None:
        pass


# The step of a probe that reads forward through a decoded layer (``WalkSalvage``).
_PROBE_STEP = 1 << 20


class WalkSalvage:
    """What a sequential reader's walk uses to search past damage in the layer it
    reads: built by archivey for each layer a random-access walk reads, and handed
    out by ``ReaderContext._salvage(stream)`` (``None`` when the reader does not
    salvage, or reads the layer forward only).

    ``read_at`` and :meth:`search` read the layer through views of their own and do
    not move the walk's stream; :meth:`seek` moves it, back as well as forward, to a
    header the search found. :meth:`found` records ``MEMBER_FOUND_BY_SCAN`` for a
    member about to be yielded. When the walk ends, :meth:`ending` gives the error
    to raise, after :meth:`SalvageState.finish`.
    """

    def __init__(
        self,
        *,
        state: SalvageState,
        layer: str,
        size: int | None,
        read_at: Callable[[int, int], bytes],
        open_reader: Callable[
            [int], tuple[Callable[[int, int], bytes], Callable[[], None]]
        ],
        seek: Callable[[int], None],
        position: Callable[[], int],
        report_found: Callable[[ArchiveMember, SalvageScanContext, str], None] | None,
        format_name: str,
        segments: SalvageSegments | None = None,
        counts_exactly: bool = True,
    ) -> None:
        self.state = state
        self.layer = layer
        self.size = size
        self._read_at = read_at
        self._open_reader = open_reader
        self.seek = seek
        self._position = position
        # The layer's stream segments, on a damaged compressed stream the walk reads
        # in one offset space (:meth:`search`).
        self._segments = segments
        # False where damage to the layer's codec can shift the bytes after it
        # (``salvage_segments.counts_exactly``): the searches run at every byte.
        self._counts_exactly = counts_exactly
        # On a layer of unknown size, per segment (1 on a layer without segments):
        # how far the probes have read, and the segment's end once one reached it
        # (``read_at``).
        self._held: dict[int, int] = {}
        self._ends: dict[int, int] = {}
        # The header the last search gave without searching: the one the walk
        # expected past a segment's lost bytes (:meth:`_go_on_at`).
        self._went_on_at: int | None = None
        # The member about to be yielded is one the walk could not confirm, so it
        # moves back into its data after it (``moves_back``).
        self._moves_back = False
        self._report_found = report_found
        self._format_name = format_name

    @property
    def lost_start(self) -> bool:
        """The reader was asked to find its first header by a search from 0."""
        return self.state.lost_start

    def search(
        self, search: HeaderSearch, *, start: int, base: int = 0
    ) -> SearchResult:
        """:func:`search_forward` over this layer from ``start``. A start past the
        layer's end (a header's sizes that point past it) has nothing left to
        search: the search starts at the end.

        On a layer read over the segments of a damaged compressed stream
        (``internal.salvage_segments``), codec damage the search meets ends the
        segment: the search goes on in the next segment the codec's segment search
        finds (design §5 of
        ``openspec/changes/archive/2026-12-23-salvage-stream-segments``). A segment
        whose decoded start is not known counts its records from its first byte and is
        searched at every byte (``HeaderSearch.unaligned``); a header found there
        realigns the walk for the chain it starts, since the walk reads on from it. One
        whose decoded start is known counts in the decoded stream's offsets and is
        searched at the step from ``base``. There, when this search starts at a header
        the walk expected and that header lies past the lost bytes, the walk goes on at
        it, without a search, when it passes (:meth:`_go_on_at`).

        On a layer whose codec may hand out a wrong count of bytes before its check
        fails (``counts_exactly``), every search runs at every byte."""
        self._moves_back = False
        if not self._counts_exactly and search.unaligned is not None:
            search, base = search.unaligned, 0
        self._went_on_at = None
        if self.size is not None:
            start = min(start, self.size)
        segments = self._segments
        if segments is None:
            read, close = self._open_reader(start)
            try:
                return search_forward(
                    self.state,
                    read,
                    search,
                    start=start,
                    end=self.size,
                    base=base,
                    layer=self.layer,
                )
            finally:
                close()
        expected: int | None = start
        while True:
            result, damage = self._search_segment(segments, search, start, base)
            if damage is None or result.found is not None or result.limit_reached:
                return result
            origin = segments.next_origin(damage)
            if origin is None:
                return SearchResult(None, segments.codec_limit)
            if expected is not None:
                segments.confirm_hint(expected, origin, search, self.state)
                at = self._go_on_at(segments, search, expected, origin)
                if at is not None:
                    return SearchResult(at)
            expected = None
            start = origin

    def _search_segment(
        self, segments: SalvageSegments, search: HeaderSearch, start: int, base: int
    ) -> tuple[SearchResult, CorruptionError | None]:
        """:meth:`search` within the segment ``start`` is in, and the codec damage
        that ended the segment there, if the search met it: the layer ends there for
        the search."""
        number, segment = segments.segment(start)
        shift = segments.space_origin(start)
        known = segment is None or segment.decoded_start is not None
        if not known and search.unaligned is not None:
            search, base = search.unaligned, 0
        elif not known:
            base = 0
        damage: CorruptionError | None = None
        read, close = self._open_reader(start)

        def read_segment(offset: int, n: int) -> bytes:
            nonlocal damage
            if damage is not None:
                return b""
            data = b""
            try:
                data = read(offset + shift, n)
                if len(data) < n:
                    # Fewer bytes than asked: the segment ends there, on its damage
                    # or at the stream's end. One byte more tells which; the
                    # search still looks at the bytes before it.
                    read(offset + shift + len(data), 1)
            except CorruptionError as exc:
                if not self.is_damage(exc) or segments.failed(exc) is None:
                    raise
                damage = exc
            return data

        try:
            result = search_forward(
                self.state,
                read_segment,
                search,
                start=start - shift,
                base=base,
                layer=self.layer,
                segment=None if segment is None else number,
                decoded_offset_known=known,
            )
        finally:
            close()
        found = None if result.found is None else result.found + shift
        return SearchResult(found, result.limit_reached), damage

    def _go_on_at(
        self,
        segments: SalvageSegments,
        search: HeaderSearch,
        expected: int,
        origin: int,
    ) -> int | None:
        """Where the walk goes on in the segment just mounted at ``origin``: the
        header it expected at ``expected`` (where the search started), when both
        segments count in the decoded stream's offsets, that header lies past the
        lost bytes, and it passes the search's check (design §5, first row). ``None``
        otherwise: the search runs from the segment's first byte, which covers the
        bytes before it."""
        if expected >= origin:
            # A size that points past the span of the segment the walk was in: its
            # offset counts in a later segment's, not where the header would be.
            return None
        before = segments.segment(expected)[1]
        after = segments.segment(origin)[1]
        if (before is not None and before.decoded_start is None) or (
            after is None or after.decoded_start is None
        ):
            return None
        at = segments.space_origin(origin) + (
            expected - segments.space_origin(expected)
        )
        if not origin <= at < segments.end(origin):
            return None
        # Read forward to it, as every probe past the bytes known to be there does
        # (:meth:`read_at`), rather than seek to an offset a size field gave.
        window = self.read_at(at, search.max_header_size)
        if search.find_header(window, 0, 1) != 0:
            return None
        self._went_on_at = at
        return at

    def moves_back(self) -> bool:
        """Whether the walk moves back into the data of the member it yielded last,
        to search on, so the skip past that data can wait (``_skip_data`` in the
        adapter). Asked once per member: it answers ``False`` again after."""
        moves_back, self._moves_back = self._moves_back, False
        return moves_back

    def after(self, header: int) -> int:
        """Where a search starts that must not find the header at ``header`` again
        (a member past the damage that nothing confirms): the search rounds it up to
        the next candidate position."""
        return header + 1

    def read_at(self, offset: int, n: int) -> bytes:
        """Up to ``n`` bytes of the layer from ``offset``, for a check of a header
        the search did not read: the next one, or the first one's magic.

        On a decoded layer of unknown size, a probe past the bytes known to be there
        reads forward to ``offset`` rather than seeking there. A decoder that has not
        reached its end takes a seek to any offset, and the decoded-bytes budget would
        charge the whole gap, up to an offset a damaged size field gave, without
        decoding it. The walk keeps how far its probes have read (``_held``) and,
        once one reaches it, the layer's end (``_ends``): a later probe reads forward
        only past what they read, a probe behind it reads its bytes where they are,
        and a probe at or past the end reads nothing. So the walk's probes together
        read forward through the layer at most once, however many headers the search
        finds. Over a damaged compressed stream's segments, each segment keeps these
        bounds of its own.

        A probe the decoding limits refuse (the ratio limit, or the listing's budget)
        reads as nothing: the candidate fails its check, and the pass ends in the first
        damage, not in the limit. So does a probe past damage in a decoded layer (a
        codec stream cut or corrupt before ``offset``): the layer ends there for the
        probes. An exception ``on_source_read`` raised is not damage and propagates.
        """
        if self.size is not None:
            return self._read_at_refused_as_nothing(offset, n)
        key, origin = self._segment_of(offset)
        end = self._ends.get(key)
        if n <= 0 or (end is not None and offset >= end):
            return b""
        position = self._position()
        if self._segment_of(position)[0] != key:
            position = origin
        start = max(position, self._held.get(key, origin))
        segments = self._segments
        read_ahead = segments is not None and segments.stream.remembers(offset)
        if offset <= start or read_ahead:
            data = self._read_at_refused_as_nothing(offset, n)
        else:
            data = self._read_forward(key, start, offset, n)
        if data:
            self._held[key] = max(self._held.get(key, origin), offset + len(data))
        else:
            # The segment ends at ``offset`` or before, or the limits refuse a read
            # there: a later probe there reads nothing either, without a read.
            self._ends[key] = offset if end is None else min(end, offset)
        return data

    def _segment_of(self, offset: int) -> tuple[int, int]:
        """The number of the segment ``offset`` is in, and its first offset: 1 and 0
        on a layer without segments. The probes' bounds are per segment, since each
        ends at damage of its own."""
        segments = self._segments
        if segments is None:
            return 1, 0
        number = segments.stream.segment_at(offset)
        return number, segments.stream.origin(number)

    def _read_at_refused_as_nothing(self, offset: int, n: int) -> bytes:
        try:
            return self._read_at(offset, n)
        except AlwaysStopResourceLimitError:
            return b""
        except CorruptionError as exc:
            # A decoded layer damaged before ``offset`` (a codec stream cut or
            # corrupt there): the probe reads nothing, as at the layer's end. The
            # walk's own read reaches that damage, if anything does.
            if not self.is_damage(exc):
                raise
            return b""

    def _read_forward(self, key: int, start: int, offset: int, n: int) -> bytes:
        """``read_at`` past ``start``, the furthest offset of segment ``key`` known to
        be there: read forward from it, noting how far the segment goes."""
        at = start
        read, close = self._open_reader(start)
        try:
            while at < offset:
                got = len(read(at, min(offset - at, _PROBE_STEP)))
                if not got:
                    return b""
                at += got
                self._held[key] = max(self._held.get(key, at), at)
            return read(offset, n)
        except AlwaysStopResourceLimitError:
            return b""
        except CorruptionError as exc:
            # The decoded layer is damaged past ``at``: it ends there for the
            # probes, so a later one does not decode up to the damage again.
            if not self.is_damage(exc):
                raise
            end = self._ends.get(key)
            self._ends[key] = at if end is None else min(end, at)
            return b""
        finally:
            close()

    def holds(self, end: int) -> bool:
        """Whether the layer has bytes up to ``end``: a member past the damage whose
        data runs past the layer's end is not listed, since reading it would stop the
        pass. On a decoded layer of unknown size, ``end`` within what the probes have
        read is held without a read, and a probe the limits refuse is not held."""
        if self.size is not None:
            return end <= self.size
        key, origin = self._segment_of(end - 1)
        position = self._position()
        if self._segment_of(position)[0] != key:
            position = origin
        if end <= max(self._held.get(key, origin), position):
            return True
        return len(self.read_at(end - 1, 1)) == 1

    def found(
        self,
        member: ArchiveMember,
        *,
        offset: int,
        confirmed: bool,
        unchecked: tuple[str, ...] = ("position",),
        searched: bool = True,
        held: bool = False,
    ) -> None:
        """Record ``MEMBER_FOUND_BY_SCAN`` for ``member``, before it is yielded:
        found by the search (``searched``), walked on to after a member the search
        found, or (``held``) a hard link the walk read whole before the damage and
        held for data that no link before the damage carried (``"held_link"``)."""
        if not held:
            # A held link has no data to move back into.
            self._moves_back = not confirmed
        # The header the walk went on at past a segment's lost bytes, at a decoded
        # offset the stream's structure gives, or a member the walk reached on from
        # it before any later search: its position is checked.
        went_on = searched and not held and offset == self._went_on_at
        walked = not held and self._went_on_at is not None
        if walked:
            unchecked = tuple(u for u in unchecked if u != "position")
        segment, known, shown = None, True, offset
        if self._segments is not None:
            number, found_segment = self._segments.segment(offset)
            if found_segment is not None:
                segment = number
                known = found_segment.decoded_start is not None
                shown = offset - self._segments.space_origin(offset)
        if self._report_found is None:
            return
        if held:
            where = (
                "as a hard link: the walk read its header whole before the damage, "
                "but its data never came with a later link before the damage"
            )
        elif went_on:
            where = (
                "where the walk expected its header after the bytes the compressed "
                "stream lost"
            )
        elif searched:
            where = "by a header search"
        elif walked:
            where = (
                "by walking on from a member the walk went on at past the bytes the "
                "compressed stream lost"
            )
        else:
            where = "by walking on from a member a header search found"
        if held:
            # Size 0, read whole by the normal walk: no sizes of its own to check.
            how = (
                "the header after it passes too"
                if confirmed
                else "the header after it is the damage"
            )
        elif confirmed:
            how = "the header after its data passes too"
        else:
            how = "nothing after it confirms it, so its sizes are unchecked"
        self._report_found(
            member,
            SalvageScanContext(
                member_name=member.name,
                format=self._format_name,
                method=(
                    "held_link"
                    if held
                    else "stream_segment"
                    if walked
                    else "header_search"
                ),
                offset=shown,
                confirmed=confirmed,
                unchecked=unchecked,
                segment=segment,
                decoded_offset_known=known,
            ),
            f"Salvage found {self._format_name} member {member.name!r} {where}, "
            f"at offset {shown}{_in_layer(self.layer, None, segment)}"
            + (
                ""
                if known
                else " (counted from the segment's first byte: the size of the bytes "
                "lost before it is not known)"
            )
            + f"; {how}.",
        )

    def alignment_of(self, at: int) -> int | None:
        """The offset that names the alignment of later searches for a header at
        ``at``: ``at`` itself, or over a damaged compressed stream's segments, its
        offset in the decoded stream when its segment's decoded start is known.
        ``None`` in a segment whose decoded start is not known: its offsets count from
        its own first byte, so they say nothing about the decoded stream's alignment,
        and its searches run at every byte anyway (:meth:`search`)."""
        segments = self._segments
        if segments is None:
            return at
        segment = segments.segment(at)[1]
        if segment is not None and segment.decoded_start is None:
            return None
        return at - segments.space_origin(at)

    def rejected(self, at: int) -> int:
        """Where the search goes on after the walk rejected the header it found at
        ``at`` (its parse failed, or its data runs past the layer): ``at``, or the
        first byte of ``at``'s segment when ``at`` is the header the walk went on
        at past a segment's lost bytes. That header passed only the search's light
        check, so the bytes between the segment's start and it are still to search
        (design §5). The search from there does not go on at ``at`` again: only a
        search that meets a segment's damage goes on."""
        segments = self._segments
        if segments is None or at != self._went_on_at:
            return at
        self._went_on_at = None
        stream = segments.stream
        return stream.origin(stream.segment_at(at))

    def ends_segment(self, error: BaseException) -> bool:
        """Whether ``error`` is codec damage that ends a segment of the damaged
        compressed stream this layer reads, wherever the walk's read met it: the
        walk searches on from there, and the search goes on in the next segment
        (:meth:`search`)."""
        return (
            self._segments is not None
            and self.is_damage(error)
            and self._segments.failed(error) is not None
        )

    @staticmethod
    def is_damage(error: BaseException) -> bool:
        """Whether ``error``, a ``CorruptionError`` the walk caught, is damage the
        search may go past. An exception ``ArchiveyConfig.on_source_read`` raised is
        the caller's own, whatever its type: the walk raises it unchanged."""
        return not from_source_callback(error)

    def ending(self, error: ArchiveyError) -> ArchiveyError:
        """Finish the walk's salvage records and give the damage error to raise."""
        self.state.finish()
        return noting_search_limit(self.state, error)


def walk_salvage(context: ReaderContext, stream: ForwardStream) -> WalkSalvage | None:
    """The salvage search of the layer ``stream`` reads, or ``None`` when the caller did
    not ask for salvage. A reader's walk calls this once, before its first header.

    It is the one place a reader reaches the context's salvage hook, so that readers
    bound for a plugin package read no private attribute of ``ReaderContext``. Plugins
    get salvage later through a hook of their own
    (openspec/changes/archive/2026-12-06-salvage-mode,
    design decision 4)."""
    search = context._salvage
    return search(stream) if search is not None else None
