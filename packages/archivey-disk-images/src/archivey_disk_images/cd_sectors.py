"""Raw CD sector images (the ``.bin`` of a ``.bin``/``.cue`` pair), read as plain ISO.

A raw dump keeps every sector whole: a 12-byte sync, a 4-byte header (address and
mode), the payload, and error-correction bytes, 2352 bytes in all, or 2448 with 96
bytes of subchannel data after it. A plain ``.iso`` keeps only the 2048 bytes of user
data of each sector. For the two data layouts, Mode 1 and Mode 2 Form 1, stripping
every sector to those 2048 bytes gives a byte-identical ``.iso``, so the ISO reader
reads the image through a view that does just that (:func:`cooked_source`).

Each sector read is checked: its sync, and its mode byte (and for Mode 2 the Form 1
bit of the subheader) must match the first sector's. A sector that is not a data
sector of that layout (an audio track after the data track, a Form 2 sector of a
Video CD or an XA file, or bytes at a shifted offset) fails the read rather than
handing the ISO reader 2048 wrong bytes. The EDC and ECC bytes are not checked.

This view reads the first track. A later data session of the same image is found from
the addresses in the sector headers (``cd_sessions``) or from a ``.cue`` sheet
(``cue_sheet``); on a mixed-mode disc (data first, audio after) the filesystem is all in
the first track.
"""

from __future__ import annotations

import io
import typing
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO, cast

from archivey.exceptions import CorruptionError, UnsupportedFeatureError
from archivey.formats import ReaderSource, read_at_stream
from archivey_disk_images import ISO

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

RAW_SECTOR_SYNC = b"\x00" + b"\xff" * 10 + b"\x00"
"""The 12 bytes that open every sector of a raw dump. A plain ``.iso`` never starts
with them: its first 32 KiB is the system area, zeros or a boot record."""

RAW_SECTOR_SIZES = (2352, 2448)
"""A full raw sector, and the same with 96 bytes of subchannel data appended."""

USER_DATA_SIZE = 2048

PROBE_SIZE = max(RAW_SECTOR_SIZES) + len(RAW_SECTOR_SYNC)
"""Bytes from the start of the file that :func:`raw_sector_layout` needs."""

LEAD_IN_SECTORS = 4_500
"""The shortest gap between two sessions: a lead-in alone is one minute. A pregap
(150 sectors) left out of the file moves the addresses much less."""

_ADDRESS_ORIGIN = 150
"""Header addresses count from two seconds (150 sectors) before sector 0."""


def sector_address(header: bytes) -> int | None:
    """The address a raw sector's header names, or ``None`` when its three BCD bytes
    are not a valid minutes, seconds and frames."""
    if len(header) < 15:
        return None
    values = []
    for byte in header[12:15]:
        high, low = byte >> 4, byte & 0x0F
        if high > 9 or low > 9:
            return None
        values.append(high * 10 + low)
    minutes, seconds, frames = values
    if seconds >= 60 or frames >= 75:
        return None
    return (minutes * 60 + seconds) * 75 + frames - _ADDRESS_ORIGIN


HEADER_SIZE = 24
"""Sync, address, mode and the Mode 2 subheader: what tells a data sector and its
address."""


# How many sectors one read of the underlying source covers (about 150 KB raw).
_SECTORS_PER_READ = 64


@dataclass(frozen=True)
class RawSectorLayout:
    """What the first sector (and where the second one starts) says about the image."""

    mode: int
    form2: bool
    sector_size: int | None
    """2352 or 2448; ``None`` when no second sector starts at either."""

    @property
    def readable(self) -> bool:
        """Whether the ISO reader can read the image through :func:`cooked_source`."""
        return self.mode in (1, 2) and not self.form2 and self.sector_size is not None

    @property
    def cooked(self) -> bool:
        """A ``.cue`` track of 2048-byte sectors (``MODE1/2048``): user data only."""
        return self.sector_size == USER_DATA_SIZE

    @property
    def data_offset(self) -> int:
        """Where the 2048 bytes of user data start in a sector: after the 16-byte
        header, and for Mode 2 also after the 8-byte subheader."""
        if self.cooked:
            return 0
        return 16 if self.mode == 1 else 24

    def describe(self) -> str:
        if self.mode == 1:
            text = "Mode 1"
        elif self.mode == 2:
            text = "Mode 2 Form 2" if self.form2 else "Mode 2 Form 1"
        else:
            text = f"unknown sector mode {self.mode}"
        if self.sector_size is not None:
            text += f", {self.sector_size}-byte sectors"
        return text

    def raw_range(self, start: int, end: int) -> tuple[int, int]:
        """The raw bytes holding cooked bytes ``[start, end)``: whole sectors."""
        assert self.sector_size is not None
        if end <= start:
            raw = start // USER_DATA_SIZE * self.sector_size
            return raw, raw
        first = start // USER_DATA_SIZE
        last = (end - 1) // USER_DATA_SIZE + 1
        return first * self.sector_size, last * self.sector_size


def raw_sector_layout(head: bytes) -> RawSectorLayout | None:
    """The layout of a raw CD sector image starting with ``head``, else ``None``.

    ``head`` is the first :data:`PROBE_SIZE` bytes of the file (fewer when it is
    shorter). Byte 15 is the sector mode. For Mode 2, bit ``0x20`` of the submode byte
    (offset 18, in the subheader) separates Form 1, whose 2048-byte payload holds a
    filesystem, from Form 2, whose 2324-byte payload is video or audio and holds none.
    The sector size is where the second sync lands.
    """
    if not head.startswith(RAW_SECTOR_SYNC) or len(head) < 24:
        return None
    mode = head[15]
    form2 = mode == 2 and bool(head[18] & 0x20)
    sizes = [
        size
        for size in RAW_SECTOR_SIZES
        if head[size : size + len(RAW_SECTOR_SYNC)] == RAW_SECTOR_SYNC
    ]
    return RawSectorLayout(mode, form2, sizes[0] if sizes else None)


class _SectorChecker:
    """Checks raw sectors against the layout, and knows the image's cooked size."""

    def __init__(
        self,
        layout: RawSectorLayout,
        archive_name: str | None,
        raw_size: int,
        where: str = "Raw CD sector",
    ) -> None:
        self.where = where
        assert layout.sector_size is not None
        self.layout = layout
        self.sector_size = layout.sector_size
        self.archive_name = archive_name
        self.raw_size = raw_size
        full, rest = divmod(raw_size, self.sector_size)
        tail = max(0, min(USER_DATA_SIZE, rest - layout.data_offset))
        self.cooked_size = full * USER_DATA_SIZE + tail

    def _is_form2(self, sector: bytes) -> bool:
        """Whether ``sector`` is a Mode 2 Form 2 one. Without the sync or with another
        mode byte it is no Mode 2 sector, and its byte 18 says nothing."""
        return (
            self.layout.mode == 2
            and sector[:12] == RAW_SECTOR_SYNC
            and sector[15] == 2
            and bool(sector[18] & 0x20)
        )

    def problem(self, sector: bytes) -> str | None:
        """Why ``sector`` is not a data sector of this layout, or ``None``."""
        if self.layout.cooked or len(sector) < self.layout.data_offset:
            return None  # a cut sector: its payload is short, which the size says
        if sector[:12] != RAW_SECTOR_SYNC:
            return "it does not start with the sector sync"
        if sector[15] != self.layout.mode:
            return f"it is a mode {sector[15]} sector, not mode {self.layout.mode}"
        if self._is_form2(sector):
            return "it is a Mode 2 Form 2 sector"
        return None

    def check(self, index: int, sector: bytes) -> None:
        problem = self.problem(sector)
        if problem is None:
            return
        if self._is_form2(sector):
            raise UnsupportedFeatureError(
                f"{self.where} {index} is a Mode 2 Form 2 sector (video or audio, as "
                "on a Video CD or in a CD-XA file); its payload is not ISO 9660 data, "
                "and reading it is not supported.",
                source_format=ISO,
                archive_name=self.archive_name,
            )
        raise CorruptionError(
            f"{self.where} {index} is not a {self.layout.describe()} data sector: "
            f"{problem}. The data track may end before this point (a later track "
            "needs the .cue sheet), or the image is damaged.",
            source_format=ISO,
            archive_name=self.archive_name,
        )

    def is_data_sector(self, sector: bytes) -> bool:
        return self.problem(sector) is None


# Reads the user data of sectors from the first given up to (not including) the
# second, or of fewer of them: at least the first one, unless it is past the end.
_Loader = Callable[[int, int], bytes]
# A source's ``view`` and ``read_at``.
_Access = tuple[Callable[[int, int | None], BinaryIO], Callable[[int, int], bytes]]


def read_span_at(
    read_at: Callable[[int, int], bytes], start: int, end: int
) -> Callable[[int, int], bytes]:
    """Read ``start`` up to ``end`` in one call of ``read_at``, and return a
    ``read_at`` that answers from it, and from the source outside it."""
    span = read_at(start, end - start)

    def held(offset: int, n: int) -> bytes:
        at = offset - start
        if 0 <= at and at + n <= len(span):
            return span[at : at + n]
        return read_at(offset, n)

    return held


class _CookedRuns:
    """The user data from cooked offset ``start`` up to ``end``, read a run of
    sectors at a time: :meth:`read_at` is what ``read_at_stream`` reads."""

    def __init__(self, load: _Loader, start: int, end: int) -> None:
        self._load_run = load
        self._start = start
        self._end = end
        # The user data of a run of sectors, back to back, from cooked _cache_at.
        self._cache_at = 0
        self._cache = b""

    def read_at(self, offset: int, n: int) -> bytes:
        """Up to ``n`` bytes from ``offset`` past the start: what the run of sectors
        that holds it has."""
        at = self._start + offset
        if not self._cache_at <= at < self._cache_at + len(self._cache):
            sector = at // USER_DATA_SIZE
            last = (self._end - 1) // USER_DATA_SIZE + 1
            self._cache = self._load_run(sector, max(sector + 1, last))
            self._cache_at = sector * USER_DATA_SIZE
        inner = at - self._cache_at
        return self._cache[inner : inner + n]


class CookedSource(ReaderSource):
    """A :class:`ReaderSource` over a raw sector image's user data.

    ``raw_range`` maps a cooked byte range back to the raw sectors that hold it, for
    the read hints a reader hands archivey; ``data_end`` finds where the data track
    stops after a point, for the ISO reader's trailing-data check.
    """

    def __init__(
        self,
        raw: ReaderSource,
        layout: RawSectorLayout,
        raw_size: int,
        archive_name: str | None,
    ) -> None:
        checker = _SectorChecker(layout, archive_name, raw_size)
        self.layout = layout
        self._raw = raw
        self._checker = checker
        view, read_at = self._cooked(raw.read_at)
        super().__init__(view, checker.cooked_size, raw.path, read_at)

    @property
    def raw_size(self) -> int:
        """The length of the raw image file."""
        return self._checker.raw_size

    def _cooked(self, raw_read_at: Callable[[int, int], bytes]) -> _Access:
        """``view`` and ``read_at`` over the user data of the sectors ``raw_read_at``
        reads."""
        checker = self._checker

        def load(first: int, end: int) -> bytes:
            return load_sectors(raw_read_at, checker, first, end - first, 0, first)

        return cooked_access(load, checker.cooked_size)

    @property
    def remote(self) -> bool:
        """Whether the raw image is read over a network. ``max_read_hints`` says 0
        here, as a hint names bytes of the raw file and not of the user data."""
        return self._raw.max_read_hints > 0

    def read_span(self, start: int, end: int) -> Callable[[int, int], bytes]:
        """Fetch the raw sectors that hold cooked bytes ``start`` up to ``end`` in one
        read, and return a ``read_at`` that answers from them. A damaged sector fails
        only a read that asks for it."""
        lo, hi = self.raw_range(start, end)
        _, read_at = self._cooked(read_span_at(self._raw.read_at, lo, hi))
        return read_at

    def raw_range(self, start: int, end: int) -> tuple[int, int]:
        lo, hi = self.layout.raw_range(start, end)
        return min(lo, self._checker.raw_size), min(hi, self._checker.raw_size)

    def data_end(self, start: int, limit: int) -> int:
        """The cooked offset where the data sectors from ``start`` stop.

        Reads sector headers until one is not a data sector of the layout (the next
        track, which only the ``.cue`` sheet describes), the file ends, or ``limit``
        cooked bytes are covered, whichever comes first.
        """
        checker = self._checker
        size = checker.sector_size
        sector = start // USER_DATA_SIZE
        end = min(checker.cooked_size, start + limit)
        while sector * USER_DATA_SIZE < end:
            header = self._raw.read_at(sector * size, 24)
            if not checker.is_data_sector(header):
                return max(start, sector * USER_DATA_SIZE)
            sector += 1
        return end


def load_sectors(
    read_at: Callable[[int, int], bytes],
    checker: _SectorChecker,
    first: int,
    count: int,
    file_offset: int,
    index: int,
) -> bytes:
    """The user data of up to ``count`` sectors (at most a read's worth) from sector
    ``first`` of a file whose sector 0 is at ``file_offset``, each checked; ``index``
    names the first one in an error. A sector read ahead that is not a data sector
    ends the run there: it fails only when a read asks for it."""
    size = checker.sector_size
    count = max(1, min(_SECTORS_PER_READ, count))
    raw = read_at(file_offset + first * size, count * size)
    offset = checker.layout.data_offset
    parts = []
    for i in range(0, len(raw), size):
        one = raw[i : i + size]
        if i and not checker.is_data_sector(one):
            break
        checker.check(index + i // size, one)
        parts.append(one[offset : offset + USER_DATA_SIZE])
    return b"".join(parts)


def cooked_access(load: _Loader, size: int) -> _Access:
    """``ReaderSource``'s ``view`` and ``read_at`` over ``size`` bytes of user data
    that ``load`` reads sector by sector."""

    def view(start: int, length: int | None) -> BinaryIO:
        start = min(start, size)
        end = size if length is None else min(size, start + max(0, length))
        runs = _CookedRuns(load, start, end)
        return io.BufferedReader(  # type: ignore[return-value]
            cast(io.RawIOBase, read_at_stream(runs.read_at, end - start)),
            buffer_size=USER_DATA_SIZE,
        )

    def read_at(offset: int, n: int) -> bytes:
        with view(offset, n) as stream:
            return stream.read(n)

    return view, read_at


def cooked_source(
    source: ReaderSource, layout: RawSectorLayout, archive_name: str | None
) -> CookedSource:
    """``source``'s user data, sector by sector, for a readable ``layout``."""
    size = source.size
    if size is None:
        with source.view(0) as whole:
            size = whole.seek(0, io.SEEK_END)
    return CookedSource(source, layout, size, archive_name)


def data_sector_address(checker: _SectorChecker, header: bytes) -> int | None:
    """The address a data sector of ``checker``'s layout names, from its first
    :data:`HEADER_SIZE` bytes; ``None`` for a sector that is not one, or is cut."""
    if len(header) < HEADER_SIZE or not checker.is_data_sector(header):
        return None
    return sector_address(header)
