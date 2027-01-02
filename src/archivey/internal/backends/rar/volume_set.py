"""The volumes of one RAR archive, as its reader found them.

The header walk needs these under every setting, listing included. The files made
from them for ``unrar`` and ``unar`` are :mod:`.spool`'s.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from archivey.internal.reader_state import refuse_reentered_read
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.streamtools import SharedSource
from archivey.internal.volumes import (
    ConcatenatedFile,
    discover_volume_siblings,
    rar_volume_number,
)


def _gapped_volume_numbers(paths: list[Path]) -> list[int] | None:
    """Each volume's number in its set, when the names leave a gap; else ``None``.

    Discovery returns the volumes present in order (``discover_volume_siblings``).
    A set whose names number it ``1..N`` needs no numbers; one missing volume 1 or
    a middle volume does, so the parse checks each volume against its own number and
    the reader knows where the gaps are. Names that do not number the set, or not
    in increasing order, leave it as given.
    """
    numbers = [rar_volume_number(path.name) for path in paths]
    if any(number is None for number in numbers):
        return None
    known = [number for number in numbers if number is not None]
    if any(later <= earlier for earlier, later in itertools.pairwise(known)):
        return None
    if known == list(range(1, len(known) + 1)):
        return None
    return known


class RarVolumeSet:
    """The volumes one RAR reader parses: files, or streams, and their numbers.

    Made empty with the reader; :meth:`open` fills it in before the parse, and the
    reader sets :attr:`old_numbering` from the parse, and :attr:`numbers` when the
    parse shows that a lone file is a later volume.
    """

    def __init__(self, source: ArchiveSource, *, discover: bool) -> None:
        self._source = source
        # Whether to look for the other volumes beside a path
        # (``ArchiveyConfig.discover_volumes``).
        self._discover = discover
        # The source this reader parses, made by :meth:`open`.
        self._shared: SharedSource | None = None
        # Where the RAR starts in the copy a program reads: detection's payload offset
        # for a lone self-extracting file, 0 for a volume set (see :meth:`open`).
        self.origin = 0
        # Where volume 1's parse starts, for a discovered set whose first volume has
        # a prefix; 0 otherwise.
        self.volume0_parse_origin = 0
        # Whether the set names its volumes under the RAR 1.5-2.x scheme
        # (``name.rar``, ``name.r00`` ...), from the parse.
        self.old_numbering = False
        self.paths: list[Path] = []
        # Each discovered volume's 1-based number in its set, read from its name,
        # when the set has a gap: volume 1 missing, or one in the middle. ``None``
        # for a set numbered 1..N, which is every set but those. See
        # :meth:`segment_start`.
        self.numbers: list[int] | None = None
        # A lone path whose name numbers it as a later volume (``x.part3.rar``).
        self.lone_number: int | None = None
        # The volumes of a set given as streams.
        self.stream_items: list[Path | BinaryIO] = []
        self._owned_concat: ConcatenatedFile | None = None

    @property
    def shared(self) -> SharedSource:
        assert self._shared is not None
        return self._shared

    def open(
        self,
        wrap: Callable[[BinaryIO], BinaryIO] | None,
        origin: int,
    ) -> tuple[SharedSource, int | None]:
        """Build the source the parse reads, discovering the volumes as needed.

        Returns it and the number of volumes the set has, or ``None`` when the
        source does not say. ``origin`` is where the RAR starts in the source;
        :attr:`origin` keeps it for a lone archive. ConcatenatedFile and parser
        ``tell()`` offsets are file-absolute (each volume contributes its full size,
        stub included), so stored reads must not also shift by the origin; that is
        why a discovered multi-volume set zeroes it after copying it to
        :attr:`volume0_parse_origin`.
        """
        shared, count = self._join(wrap)
        self._shared = shared
        self.origin = origin
        if origin and self.set_size() > 1:
            self.volume0_parse_origin = origin
            self.origin = 0
        return shared, count

    def _join(
        self, wrap: Callable[[BinaryIO], BinaryIO] | None
    ) -> tuple[SharedSource, int | None]:
        source = self._source
        path = source.path
        if path is not None:
            siblings = discover_volume_siblings(path) if self._discover else None
            if siblings is not None and len(siblings) > 1:
                # The source reads volume 1 only; ``unrar`` walks the set on disk, and
                # the header walk reads across it through a join this reader builds.
                # That join is the one source-level object a backend still opens and
                # closes itself, because the boundary hands RAR volume 1's path.
                self.paths = siblings
                source.note_volumes(siblings)
                self.numbers = _gapped_volume_numbers(siblings)
                concat = ConcatenatedFile(siblings)
                self._owned_concat = concat
                return SharedSource(
                    concat, wrap_handle=wrap, refuse_reentry=refuse_reentered_read
                ), len(siblings)
            self.paths = [path]
            number = rar_volume_number(path.name)
            if number is not None and number > 1:
                # Possibly a later volume with none of its set beside it; only the
                # parse can tell (``RarReader._parse_archive``).
                self.lone_number = number
            return SharedSource(
                source, wrap_handle=wrap, refuse_reentry=refuse_reentered_read
            ), None

        joined = source.joined
        # A RAR file cut into byte slices (``x.rar.part1`` …) is one RAR file once
        # joined, read as a stream below; only RAR's own volumes are a set here.
        if isinstance(joined, ConcatenatedFile) and not source.is_byte_slices:
            paths = source.volume_paths
            if paths:
                # An explicit list of volume files is used as given, in the order
                # given. Whether unrar may read them in place is decided after the
                # parse (``RarSpool.choose_unrar_paths``).
                self.paths = paths
                return SharedSource(
                    source, wrap_handle=wrap, refuse_reentry=refuse_reentered_read
                ), len(paths)
            # Stream volumes: parse from the originals; copy for unrar only when
            # a member actually needs one (``RarSpool.ensure_archive_path``).
            items = joined.volume_items
            self.stream_items = items
            return SharedSource(
                source, wrap_handle=wrap, refuse_reentry=refuse_reentered_read
            ), len(items)

        # Single non-path stream — materialize later when unrar is needed.
        return SharedSource(
            source, wrap_handle=wrap, refuse_reentry=refuse_reentered_read
        ), None

    def numbers_or_default(self) -> list[int]:
        """Each volume's number in its set: :attr:`numbers`, or ``1..N``."""
        if self.numbers is not None:
            return self.numbers
        return list(range(1, len(self.paths) + 1))

    def segment_start(self, volume_index: int) -> int | None:
        """The first volume of the unbroken run that holds volume ``volume_index``.

        ``volume_index`` counts from 0, as a member's header records it. ``None``
        for a set with no gap. ``unrar`` finds later volumes by name from the one it
        is given and stops at the first that is missing, so a member past a gap is
        read from the first volume after that gap; that is how ``unrar`` itself
        reads such a set, opened there (measured on 7.00).
        """
        numbers = self.numbers
        if numbers is None:
            return None
        number = volume_index + 1
        start = number
        present = set(numbers)
        while start - 1 in present:
            start -= 1
        return start

    def set_size(self) -> int:
        """Volumes in this set, whether or not they are files yet."""
        return max(len(self.paths), len(self.stream_items))

    def stream_volume_ranges(self) -> list[tuple[int, int]]:
        """``(start, size)`` per volume in the concatenated space this reader reads."""
        joined = self._source.joined
        assert isinstance(joined, ConcatenatedFile), (
            "stream volumes only come from a joined source"
        )
        return joined.volume_ranges

    def close(self) -> None:
        """Close the join :meth:`open` made over a discovered set."""
        if self._owned_concat is not None:
            try:
                self._owned_concat.close()
            except OSError:
                pass
            self._owned_concat = None
