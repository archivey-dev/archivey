"""The synthetic archives a RAR reader keeps on disk for ``unrar``, and their charges.

:mod:`.synthetic` writes a synthetic archive: the headers and packed bytes one read
needs. :class:`RarSyntheticFiles` owns the ones a reader has made and not yet
removed: one file per nonsolid read (:class:`_SyntheticFile`), and one per solid
stream (:class:`_SolidStream`), kept across reads and grown as reads reach further
in. Each is charged to the reader's spool budget (``rar.spool.RarSpool``), whose
lock guards this state too. Which file a read gets, and what goes in it, is decided
by the reader (``RarReader._synthetic_file``, ``RarReader._solid_synthetic``).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from pathlib import Path

from archivey.internal.backends.rar.spool import RarSpool
from archivey.internal.backends.rar.synthetic import SyntheticArchive, SyntheticMember


class _SyntheticFile:
    """The synthetic archive one read's ``unrar`` runs share, and its spool charge.

    It holds one member. Made on the first spawn and kept for the respawns
    after a backward seek, so the bytes are copied once. :meth:`close` removes the
    file and gives back the charge; the member stream calls it when it closes, and
    :meth:`RarSyntheticFiles.close` at reader close for any left (a password
    probe's).
    """

    def __init__(
        self,
        files: RarSyntheticFiles,
        version: int,
        members: list[SyntheticMember],
        charge: int,
    ) -> None:
        self._files = files
        self._version = version
        self._members = members
        self._charge = charge
        # One member: unrar prints it with no mask.
        self.mask: str | None = None
        self._file: SyntheticArchive | None = None
        self._closed = False
        self._lock = threading.Lock()

    def path(self) -> Path:
        with self._lock:
            if self._closed:
                raise ValueError("synthetic RAR archive is closed")
            if self._file is None:
                synthetic = SyntheticArchive(self._version)
                try:
                    synthetic.append(self._members)
                except BaseException:
                    synthetic.close()
                    raise
                self._file = synthetic
            return self._file.path

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            synthetic, self._file = self._file, None
        if synthetic is not None:
            synthetic.close()
        self._files.drop(self, self._charge)


class _SolidStream:
    """The synthetic archive of one solid stream, kept until the reader closes.

    A stream no read holds is removed earlier, its charge given back, when another
    copy does not fit the spool limit and removing it makes room
    (:meth:`RarSyntheticFiles.reserve`).

    It holds the stream's members with packed data, from the stream start, as far
    as reads have reached: a read further in appends the members between, and a
    read of a member already in it copies nothing. ``unrar`` gets the target's
    placeholder name as its mask and decodes from the stream start.
    :class:`RarSyntheticFiles` changes it only under ``RarSpool.lock``, and appends
    only while no read holds it (:attr:`readers`): ``unrar`` may still be reading
    past its target, and on Windows it opens the file with read sharing only.

    A read further in while another read holds the file starts a new generation:
    a new :class:`_SolidStream` for the same stream start, which later reads
    extend. The old one is :attr:`retired`, and removed, its charge given back,
    when its last read closes. So each packed byte is copied once per generation,
    and again after its file was removed to make room; only reads that each go
    further in while every earlier one is still open copy the stream's start again
    each time.
    """

    def __init__(self, version: int) -> None:
        self.version = version
        # Archive indices of the members in the file, in order; position = mask.
        self.indices: list[int] = []
        # The spool bytes charged for the file, given back when it is removed.
        self.charge = 0
        self.file: SyntheticArchive | None = None
        self.readers = 0
        self.retired = False

    def size(self) -> int:
        return self.file.size if self.file is not None else 0


class _SolidRead:
    """One read's hold on a :class:`_SolidStream`: the file and the mask its
    ``unrar`` runs use. :meth:`close` lets the stream grow again;
    :class:`RarSyntheticFiles` removes the file at reader close
    (:meth:`RarSyntheticFiles.close`), or earlier when another copy needs the room
    and no read holds the stream (:meth:`RarSyntheticFiles.reserve`)."""

    def __init__(
        self, files: RarSyntheticFiles, stream: _SolidStream, mask: str
    ) -> None:
        self._files = files
        self._stream = stream
        self.mask = mask
        self._closed = False

    def path(self) -> Path:
        file = self._stream.file
        if self._closed or file is None:
            raise ValueError("synthetic RAR archive is closed")
        return file.path

    def close(self) -> None:
        stream = self._stream
        files = self._files
        with files.spool.lock:
            if self._closed:
                return
            self._closed = True
            stream.readers -= 1
            if not stream.retired or stream.readers:
                return
            files.retired_streams.discard(stream)
            file, stream.file = stream.file, None
            files.spool.budget(None).release(stream.charge)
            stream.charge = 0
        if file is not None:
            file.close()


class RarSyntheticFiles:
    """The synthetic archives one RAR reader has on disk, charged to its spool.

    Every method but :meth:`drop` and :meth:`close` runs under ``spool.lock``,
    which the caller holds.
    """

    def __init__(
        self,
        spool: RarSpool,
        translated_errors: Callable[[str], AbstractContextManager[None]],
    ) -> None:
        self.spool = spool
        # The reader's ``_translated_errors``: a refused charge is raised through it.
        self._translated_errors = translated_errors
        # Synthetic archives made for ``unrar`` reads and not yet removed, so reader
        # close removes any a member stream left (:class:`_SyntheticFile`).
        self.files: set[_SyntheticFile] = set()
        # One synthetic archive per solid stream, by the archive index of its first
        # member with data, least recently read first; removed at reader close, or
        # earlier to make room (:meth:`reserve`).
        self.solid_streams: dict[int, _SolidStream] = {}
        # Older generations still held by a read (:class:`_SolidStream`).
        self.retired_streams: set[_SolidStream] = set()

    def reserve(
        self,
        charge: int,
        name: str,
        what: str,
        *,
        fallback: bool,
        keep: _SolidStream | None = None,
    ) -> bool:
        """Charge a synthetic copy to the spool budget; under ``spool.lock``.

        When the charge does not fit and removing the solid streams no read holds
        would make room, those streams are removed, least recently read first,
        until it fits; ``keep`` is the stream the copy extends, never removed. A
        read of a removed stream later copies it again. Without that, earlier reads
        would refuse a copy that fits the limit on its own. When removing them all
        would not make room, nothing is removed.

        ``fallback`` says the caller has another way to read when the charge does
        not fit (the original archive on disk, rolling volumes), and gets
        ``False``. Without one the refusal raises ``ResourceLimitError``, naming
        ``what``, and is not recorded, so a smaller copy later still fits.
        """
        # Named only when this copy refuses: a fallback's own copy names itself.
        budget = self.spool.budget(None)
        if budget.try_reserve(charge):
            return True
        idle = [
            (start, stream)
            for start, stream in self.solid_streams.items()
            if not stream.readers and stream is not keep
        ]
        if budget.would_fit(charge, freed=sum(stream.charge for _, stream in idle)):
            for start, stream in idle:
                self._drop_solid_stream(start, stream)
                if budget.try_reserve(charge):
                    return True
        if not fallback:
            budget = self.spool.budget(what)
            with self._translated_errors(name):
                # Raises for any charge try_reserve refused.
                budget.check_fits(charge)
        return False

    def _drop_solid_stream(self, start: int, stream: _SolidStream) -> None:
        """Remove ``stream``, which no read holds, and give back its charge; under
        ``spool.lock``. A retired generation is not in :attr:`solid_streams`:
        it is removed when its last read closes."""
        assert not stream.readers
        del self.solid_streams[start]
        file, stream.file = stream.file, None
        self.spool.budget(None).release(stream.charge)
        stream.charge = 0
        if file is not None:
            file.close()

    def add_file(
        self, version: int, entries: list[SyntheticMember], charge: int
    ) -> _SyntheticFile:
        """A nonsolid read's file of ``entries``, already charged ``charge``; under
        ``spool.lock``. It is written on its first spawn."""
        synthetic = _SyntheticFile(self, version, entries, charge)
        self.files.add(synthetic)
        return synthetic

    def drop(self, synthetic: _SyntheticFile, charge: int) -> None:
        """Forget a removed synthetic archive and give back its spool charge."""
        with self.spool.lock:
            if synthetic in self.files:
                self.files.discard(synthetic)
                self.spool.budget(None).release(charge)

    def touch_stream(
        self, chain: list[int], version: int
    ) -> tuple[_SolidStream | None, _SolidStream, int]:
        """The stream a read of solid ``chain`` (archive indices, from the stream
        start) uses; under ``spool.lock``.

        Returns the kept stream for ``chain[0]``, if any; the stream to read from;
        and how many members of ``chain`` that stream already holds. When it holds
        them all, the caller reads it as it is (:meth:`hold_stream`). Otherwise the
        caller appends the rest (:meth:`grow_stream`). A kept stream that a read
        holds cannot grow, so the chain then starts a new generation, empty; the old
        one is retired when the new one is written, and removed when its last read
        closes.

        The kept one is taken out and put back last, so :attr:`solid_streams` runs
        from the least recently read stream to the most, the order :meth:`reserve`
        removes idle streams in. A new stream goes in only once its file is written
        (:meth:`grow_stream`), so a copy that is refused leaves no empty entry.
        """
        start = chain[0]
        current = self.solid_streams.pop(start, None)
        if current is not None:
            self.solid_streams[start] = current
        stream = current if current is not None else _SolidStream(version)
        have = len(stream.indices)
        assert stream.indices[: len(chain)] == chain[:have]
        if have < len(chain) and stream.readers:
            # The held file cannot grow: the chain starts a new generation.
            stream = _SolidStream(version)
            have = 0
        return current, stream, have

    def hold_stream(self, stream: _SolidStream, mask: str) -> _SolidRead:
        """A read of ``stream`` as it is, printing ``mask``; under ``spool.lock``."""
        stream.readers += 1
        return _SolidRead(self, stream, mask)

    def grow_stream(
        self,
        start: int,
        current: _SolidStream | None,
        stream: _SolidStream,
        indices: list[int],
        entries: Iterable[SyntheticMember],
        charge: int,
        mask: str,
    ) -> _SolidRead:
        """Append ``entries`` (archive ``indices``), already charged ``charge``, to
        ``stream`` and hold it for a read printing ``mask``; under ``spool.lock``.

        ``stream`` is ``current`` grown, or a new generation that replaces it, which
        retires ``current``. A failed write gives the charge back, and removes a
        file it had just made.
        """
        created = stream.file is None
        try:
            if stream.file is None:
                stream.file = SyntheticArchive(stream.version, solid=True)
            stream.file.append(entries)
        except BaseException:
            self.spool.budget(None).release(charge)
            if created and stream.file is not None:
                # Nothing else holds the new file: remove it with its charge.
                stream.file.close()
                stream.file = None
            raise
        if current is not None and current is not stream:
            current.retired = True
            self.retired_streams.add(current)
        self.solid_streams[start] = stream
        stream.indices.extend(indices)
        stream.charge += charge
        return self.hold_stream(stream, mask)

    def close(self) -> None:
        """Remove every file left, kept streams and retired ones too; at reader close.

        Takes ``spool.lock`` to take them out, and closes them after releasing it:
        a :class:`_SyntheticFile` takes the lock itself to give back its charge.
        """
        with self.spool.lock:
            left = list(self.files)
            streams = [*self.solid_streams.values(), *self.retired_streams]
            self.solid_streams.clear()
            self.retired_streams.clear()
        for synthetic in left:
            synthetic.close()
        for stream in streams:
            if stream.file is not None:
                stream.file.close()
