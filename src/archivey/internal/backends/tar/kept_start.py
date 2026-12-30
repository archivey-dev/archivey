"""The decoded bytes of a small compressed TAR, kept as the listing decodes them.

A listing decodes the whole archive, and a read of one file after it decodes again from
the last restart point. For a small archive the bytes themselves are cheap to keep, and
a small file is then a slice of them (``TarReader._small_member_data``).

Only the one step for small files reads them. The walk and the ordinary member streams
read the codec stream as they would without this, so what is kept never changes a byte,
an error or a report of theirs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from archivey.internal.nesting import NestDraws

#: The most decoded bytes kept: what ``KeptRangesStream`` holds in memory too.
KEPT_START_SIZE = 8 * 1024 * 1024


class KeptStart:
    """The decoded stream from its first byte on, as far as the walk has read it with no
    gap. All of it is dropped when it passes :data:`KEPT_START_SIZE` or what is left of
    ``SpoolLimits.max_seek_bytes``, which it is charged to: the archive is not small.

    Not locked: the caller holds what guards reads of the stream.
    """

    def __init__(self, nest: NestDraws) -> None:
        self._nest = nest
        self._data: bytearray | None = bytearray()

    @property
    def dropped(self) -> bool:
        return self._data is None

    def add(self, at: int, data: bytes) -> None:
        """The walk decoded ``data`` at offset ``at``."""
        kept = self._data
        if kept is None:
            return
        have = len(kept)
        if not at <= have < at + len(data):
            return  # Kept already, or past a gap (a jump over a restart point).
        new = data[have - at :] if at < have else data
        if have + len(new) > KEPT_START_SIZE:
            self.drop()
            return
        granted = self._nest.reserve_seek_bytes(len(new))
        try:
            if granted == len(new):
                kept += new
        finally:
            # What was charged and not added: refused, or cut short by an interrupt.
            self._nest.release_seek_bytes(granted - (len(kept) - have))
        if granted < len(new):
            self.drop()

    def get(self, at: int, size: int) -> bytes | None:
        """``size`` bytes at offset ``at``, or ``None`` when not all of them are kept."""
        kept = self._data
        if kept is None or at + size > len(kept):
            return None
        # A ``memoryview`` that PyPy has not freed yet would refuse the next ``add``.
        return bytes(kept[at : at + size])

    def drop(self) -> None:
        kept, self._data = self._data, None
        if kept is not None:
            self._nest.release_seek_bytes(len(kept))
