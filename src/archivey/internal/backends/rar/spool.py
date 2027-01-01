"""The files a RAR reader hands ``unrar`` or ``unar``, and the spool budget for them.

``unrar`` and ``unar`` read only files, and find later volumes by name beside the
first. :class:`RarSpool` owns what that takes: the volume set as this reader found
it, the links and copies made so a program reads exactly those volumes, the copy of
a stream source, and the one spool budget every copy of the reader is charged to
(the synthetic archives of :mod:`.synthetic` too). Its lock guards each
check-then-write here and the reader's synthetic-archive state, so close cannot
unlink while a copy is still landing.
"""

from __future__ import annotations

import itertools
import os
import shutil
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from archivey.config import ArchiveyConfig, RarDecompressor
from archivey.internal.backends.rar.unrar import unrar_needs_staged_name
from archivey.internal.reader_state import refuse_reentered_read
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.internal.source import ArchiveSource
from archivey.internal.spool import SpoolBudget
from archivey.internal.streams.streamtools import SharedSource
from archivey.internal.volumes import (
    ConcatenatedFile,
    discover_volume_siblings,
    next_rar_volume_name,
    rar_volume_name,
    rar_volume_number,
)
from archivey.types import ArchiveFormat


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


def _unrar_finds_exactly(
    paths: list[Path], *, is_volume: bool, old_numbering: bool
) -> bool:
    """Whether unrar, given ``paths[0]``, walks exactly ``paths`` by name.

    unrar looks for each next volume by name beside the one before, under the
    scheme volume 1's MAIN header names (``old_numbering``), not under the names
    the files carry: an old-scheme set renamed ``x.part1.rar``, ``x.part2.rar`` is
    continued from ``x.part1.r00``. So each next name is predicted from that flag,
    and must be the next given file. Past the last one, no file may answer to the
    next name, nor to the old-scheme name unrar retries when that one is missing
    (``OldSchemeTested`` in unrar's ``volume.cpp``: ``x.part2.rar`` is followed by
    ``x.part2.r00``), or unrar could read it as a further volume. Before the last
    one, a missing predicted name fails ``samefile``, so the retry cannot pick a
    given file there unnoticed. A name the prediction does not cover counts as not
    found, and the set is staged.
    """
    if not is_volume:
        # unrar never looks for another file beside a non-volume archive.
        return len(paths) == 1
    try:
        current = paths[0]
        for index in range(1, len(paths) + 1):
            name = next_rar_volume_name(current.name, old_numbering=old_numbering)
            if name is None:
                return False
            candidate = current.parent / name
            if index == len(paths):
                retry = next_rar_volume_name(current.name, old_numbering=True)
                return not os.path.lexists(candidate) and (
                    retry is not None and not os.path.lexists(current.parent / retry)
                )
            if not os.path.samefile(candidate, paths[index]):
                return False
            current = candidate
    except (OSError, ValueError):
        # ValueError: a predicted name the filesystem cannot encode (a lone
        # surrogate, the name after an extension of U+D7FF and "99", on POSIX)
        # cannot exist, so unrar cannot find it either.
        return False
    return True


def _link_file(src: Path, dest: Path) -> None:
    """Make ``dest`` name ``src``'s bytes without copying them: a symlink, else a
    hard link. Raises ``OSError`` when neither is possible."""
    try:
        dest.symlink_to(src)
    except (OSError, NotImplementedError):
        os.link(src, dest)


class RarSpool:
    """The volume set of one RAR reader, the files its programs read, and its budget.

    Made empty with the reader; :meth:`open_shared` fills in the volumes before the
    parse, and the reader sets :attr:`old_numbering` from the parse. Everything else
    is made on the first read that needs it and removed by :meth:`discard_files`.
    """

    def __init__(
        self,
        *,
        source: ArchiveSource,
        config: ArchiveyConfig,
        archive_name: str | None,
        decompressor: RarDecompressor,
        usage: ResourceUsageRecorder,
    ) -> None:
        self._source = source
        self._config = config
        self._archive_name = archive_name
        self._decompressor = decompressor
        self._usage = usage
        # The source this reader parses, made by :meth:`open_shared`.
        self.shared: SharedSource | None = None
        # Where the RAR starts in the copy a program reads: detection's payload offset
        # for a lone self-extracting file, 0 for a volume set (see
        # :meth:`open_shared`).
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
        # Stream volumes, kept unmaterialized until unrar actually needs files.
        self.stream_items: list[Path | BinaryIO] = []
        # Volume files (explicit or discovered) that unrar would not find by name from
        # the first one (:meth:`choose_unrar_paths`), linked into a temp directory on
        # the first read that needs it.
        self._stage = False
        self._temp_path: Path | None = None
        self._temp_dir: Path | None = None
        self._owned_concat: ConcatenatedFile | None = None
        self._archive_path: Path | None = None
        # unar's private directory (:meth:`unar_path`) and the path in it that unar
        # is handed. The directory is removed on close.
        self._unar_dir: Path | None = None
        self._unar_path: Path | None = None
        # Guards the check-then-write in :meth:`ensure_archive_path`: without it, two
        # concurrent compressed opens could both see ``None`` and both copy, and
        # close would remove only one of the copies. The reader's synthetic-archive
        # state is under it too, because a synthetic archive is charged to the budget.
        self.lock = threading.Lock()
        # The one spool allowance for this reader's copies, made on the first copy
        # (:meth:`budget`) and kept, so a refused copy is not retried.
        self._budget: SpoolBudget | None = None

    def open_shared(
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
        shared, count = self._open_shared(wrap)
        self.shared = shared
        self.origin = origin
        if origin and self.set_size() > 1:
            self.volume0_parse_origin = origin
            self.origin = 0
        return shared, count

    def _open_shared(
        self, wrap: Callable[[BinaryIO], BinaryIO] | None
    ) -> tuple[SharedSource, int | None]:
        source = self._source
        path = source.path
        if path is not None:
            siblings = (
                discover_volume_siblings(path)
                if self._config.discover_volumes
                else None
            )
            if siblings is not None and len(siblings) > 1:
                # The source reads volume 1 only; ``unrar`` walks the set on disk, and
                # the header walk reads across it through a join this reader builds.
                # That join is the one source-level object a backend still opens and
                # closes itself, because the boundary hands RAR volume 1's path.
                self.paths = siblings
                source.note_volumes(siblings)
                self._archive_path = siblings[0]
                self.numbers = _gapped_volume_numbers(siblings)
                concat = ConcatenatedFile(siblings)
                self._owned_concat = concat
                return SharedSource(
                    concat, wrap_handle=wrap, refuse_reentry=refuse_reentered_read
                ), len(siblings)
            self.paths = [path]
            self._archive_path = path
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
                # parse (:meth:`choose_unrar_paths`).
                self.paths = paths
                self._archive_path = paths[0]
                return SharedSource(
                    source, wrap_handle=wrap, refuse_reentry=refuse_reentered_read
                ), len(paths)
            # Stream volumes: parse from the originals; copy for unrar only when
            # a member actually needs one (:meth:`ensure_archive_path`).
            items = joined.volume_items
            self.stream_items = items
            return SharedSource(
                source, wrap_handle=wrap, refuse_reentry=refuse_reentered_read
            ), len(items)

        # Single non-path stream — materialize later when unrar is needed.
        return SharedSource(
            source, wrap_handle=wrap, refuse_reentry=refuse_reentered_read
        ), None

    def _shared_source(self) -> SharedSource:
        assert self.shared is not None
        return self.shared

    def choose_unrar_paths(self, *, is_volume: bool) -> None:
        """Stage the volume files unless unrar, handed the first, reads exactly them.

        unrar finds later volumes by name beside the first, under the naming scheme
        the MAIN header names, which can differ from the one the files carry or
        the one sibling discovery matched. Unless that walk finds exactly the files
        parsed here, unrar is pointed at links to them under the set's own names
        instead (:meth:`_stage_explicit_volumes`, on the first read that needs
        unrar), so it cannot read a file this reader never parsed, or miss one it
        did.

        A file whose name unrar would misread is staged too
        (:func:`unrar_needs_staged_name`): unrar expands a wildcard in the archive
        name, so ``rep*.rar`` would also open a planted ``rep-a.rar``, or block on
        a FIFO of that name, and 6.x cuts a long one and opens the file the cut
        path names. The staged names are fixed and hold none. On POSIX
        ``open_unrar_p`` always starts ``unrar`` in the archive's directory and
        passes the name alone, so only the name counts there: a long or wildcard
        directory, the caller's or the private one in the system temp directory,
        never reaches unrar. On Windows unrar gets the whole path, so the whole
        path counts.
        """
        if self._archive_path is None or self._stage:
            return
        if (
            not any(unrar_needs_staged_name(path) for path in self.paths)
            and self.numbers is None
            and _unrar_finds_exactly(
                self.paths, is_volume=is_volume, old_numbering=self.old_numbering
            )
        ):
            return
        self._archive_path = None
        self._stage = True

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

    def unrar_path_for(self, volume_index: int) -> Path:
        """The volume ``unrar`` is pointed at to read a member whose header is in
        volume ``volume_index``.

        Volume 1, or the staged first volume, for a set with no gap. Past a gap it
        is the first volume of the member's run, under the staged names, which keep
        each volume's own number so ``unrar`` stops at the next gap.
        """
        path = self.ensure_archive_path()
        start = self.segment_start(volume_index)
        numbers = self.numbers
        if start is None or numbers is None or start == numbers[0]:
            return path
        return path.parent / rar_volume_name(
            "archive", start, old_numbering=self.old_numbering
        )

    def ensure_archive_path(self) -> Path:
        """Return a filesystem path ``unrar`` can open (materialize streams once).

        Concurrent compressed ``open()`` calls share one copy: the check-then-write
        is under :attr:`lock`, and :meth:`discard_files` runs under the same lock
        so it cannot unlink while a copy is still landing, or miss the loser's
        directory if two copies raced.
        """
        if self._archive_path is not None:
            return self._archive_path
        with self.lock:
            if self._archive_path is not None:
                return self._archive_path
            if self.stream_items:
                # Stream volumes: unrar needs sibling files on disk, so the whole set
                # is written, not just the volume holding this member. Nothing before
                # this point needed them — the listing was parsed from the originals.
                self._materialize_stream_volumes()
                assert self._archive_path is not None
                return self._archive_path
            if self._stage:
                self._stage_explicit_volumes()
                assert self._archive_path is not None
                return self._archive_path
            # Single stream source: write one temp .rar for unrar.
            budget = self.budget("the whole stream source")
            # Checked before mkstemp, so a refused archive leaves no temp file. With
            # no size known this still refuses a retry after an earlier refusal.
            budget.check_total(self.copy_size())
            path = self.spool_from(self.origin, budget)
            self._temp_path = path
            self._archive_path = path
            return path

    def _materialize_stream_volumes(self) -> None:
        """Write ordered volumes into a temp dir under the names the set's own scheme uses.

        ``name.partN.rar``, or ``name.rar``, ``name.r00``, ``name.r01`` … for a RAR
        1.5-2.x set without the new-numbering flag. ``unrar`` and ``unar`` both look
        for the next volume only under the scheme the header names: an old-style set
        written as ``partN`` reads as volume 1 alone.

        Called from :meth:`ensure_archive_path`, on the first read ``unrar``
        has to serve — not from the reader's open. Listing a stream-volume set never
        reaches this, so a caller that only lists writes nothing.

        Stream items are copied through a :class:`SharedSource` view rather than
        read directly, so the copy takes the same lock every other read of these
        volumes takes. ``Path`` items are copied by the filesystem: they are not
        shared state. Assignments to ``_archive_path`` / ``paths`` / ``_temp_dir``
        are a different lock: the caller (:meth:`ensure_archive_path`) holds
        :attr:`lock` across this method so two concurrent opens cannot each copy
        and leave the loser's directory behind on ``close()``.
        """
        items = self.stream_items
        ranges = self.stream_volume_ranges()
        budget = self.budget("every volume of the stream source")
        # The whole set is one copy, so the limit weighs the total. The joined source
        # already knows every volume's size, so an oversized set is refused here,
        # before the temp directory exists.
        budget.check_total(self.copy_size())
        temp_dir = Path(tempfile.mkdtemp(prefix="archivey-rar-vol-"))
        self._temp_dir = temp_dir
        paths: list[Path] = []
        try:
            for index, item in enumerate(items, start=1):
                # A fixed stem, not the source's name: that can hold ``*`` or ``?``,
                # which unrar expands in the archive name (unrar_expands_wildcards).
                dest = temp_dir / rar_volume_name(
                    "archive", index, old_numbering=self.old_numbering
                )
                # A file volume goes through the budget too, not ``shutil.copy2``:
                # its size was read when the set was joined, and a file that grew
                # since then must not carry the copy past the limit.
                if isinstance(item, Path):
                    with item.open("rb") as src, dest.open("wb") as out:
                        budget.copy(src, out)
                else:
                    start, size = ranges[index - 1]
                    view = self._shared_source().view(start, size)
                    try:
                        with dest.open("wb") as out:
                            budget.copy(view, out)
                    finally:
                        view.close()
                paths.append(dest)
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            self._temp_dir = None
            raise
        self.paths = paths
        self._archive_path = paths[0]

    def _stage_explicit_volumes(self) -> None:
        """Link the parsed volume files into a temp dir under the set's own names.

        The files may sit in different directories, or carry names that unrar's
        rule for this set (:func:`_unrar_finds_exactly`) does not continue, and
        unrar finds each later volume by name beside the one before. Each file is
        linked (:meth:`_link_volumes`) rather than copied; only a file the system will
        not link is copied, and only those copies are charged to ``SpoolLimits``.
        Called under :attr:`lock` from :meth:`ensure_archive_path`.
        """
        temp_dir = Path(tempfile.mkdtemp(prefix="archivey-rar-vol-"))
        self._temp_dir = temp_dir
        names = [
            temp_dir
            / rar_volume_name("archive", number, old_numbering=self.old_numbering)
            for number in self.numbers_or_default()
        ]
        try:
            self._link_volumes(
                self.paths,
                names,
                "each volume the system would not link beside the others",
            )
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            self._temp_dir = None
            raise
        self._archive_path = names[0]

    def budget(self, what: str | None) -> SpoolBudget:
        """This reader's spool budget, made on first use and kept for its lifetime.

        One budget per reader, not per attempt: a copy that was refused, or failed
        part-way, is not given a fresh allowance by the next read. Called under
        :attr:`lock`. ``what`` names the copy in the refusal; the first call that
        passes one fixes it (``None`` is a file-copy source kept by a solid pass,
        :meth:`try_reserve`, which never refuses). Neither link fallback follows a
        stream source's copy on one reader. Only a path source's files are ever linked
        for ``unar``. For unrar, :meth:`ensure_archive_path` either copies stream
        volumes or stages explicit volume files, never both.
        """
        program = (
            "unar" if self._decompressor is RarDecompressor.UNAR else "RARLAB unrar"
        )
        if self._budget is None:
            remedy: dict[str, str] = {}
            source = self._source
            if source.path is not None:
                # A file copied for unar: from where a prefixed RAR starts, or because
                # it could not be linked into unar's private directory. unrar reads
                # a path where it is.
                remedy["remedy"] = (
                    "Set RarOptions.decompressor to 'unrar', which reads an "
                    "archive file in place, or raise the limit (None removes it)."
                )
            elif source.volume_paths and self._decompressor is RarDecompressor.UNAR:
                # unar reads every set from its private directory, so where the
                # caller keeps the files does not matter; unrar can read them there.
                remedy["remedy"] = (
                    "Set RarOptions.decompressor to 'unrar', which reads "
                    "volumes in place when they sit in one directory under their "
                    "set's names, or raise the limit (None removes it)."
                )
            elif source.volume_paths:
                # Explicit volume files that could not be linked side by side.
                remedy["remedy"] = (
                    "Put the volumes in one directory under their set's names, where "
                    "they are read in place, or raise the limit (None removes it)."
                )
            self._budget = SpoolBudget(
                self._config.spool_limits,
                what=None,
                archive_name=self._archive_name,
                source_format=ArchiveFormat.RAR,
                **remedy,
            )
            self._usage.watch_spool(self._budget)
        if what is not None:
            self._budget.describe(
                f"reading this member needs {program}, which reads only files, "
                f"so {what} must be copied to a temporary location"
            )
        return self._budget

    def try_reserve(self, size: int) -> bool:
        """Charge ``size`` bytes to the spool budget if they fit; takes :attr:`lock`.

        ``False`` when they do not, and the budget is left open: a file-copy source
        kept by a solid pass is then read as it would be without the pass.
        """
        with self.lock:
            return self.budget(None).try_reserve(size)

    def release(self, size: int) -> None:
        """Give back what :meth:`try_reserve` charged; takes :attr:`lock`."""
        with self.lock:
            assert self._budget is not None
            self._budget.release(size)

    def unar_copy_size(self, sfx_offset: int) -> int | None:
        """Bytes :meth:`unar_path` copies from where the RAR starts, if known.

        ``sfx_offset`` is the stub the parser skipped past after :attr:`origin`.
        """
        size = self._shared_source().size
        if size is None:
            return None
        return max(size - self.origin - sfx_offset, 0)

    def copy_size(self) -> int | None:
        """Bytes the copy for ``unrar`` would write, or ``None`` when not known.

        Stream volumes copy every volume whole, and the joined source measured each
        one. A single stream copies from the origin to the end of the source.
        """
        if self.stream_items:
            return sum(size for _, size in self.stream_volume_ranges())
        source_size = self._shared_source().size
        if source_size is None:
            return None
        return max(source_size - self.origin, 0)

    def stream_volume_ranges(self) -> list[tuple[int, int]]:
        """``(start, size)`` per volume in the concatenated space this reader reads."""
        joined = self._source.joined
        assert isinstance(joined, ConcatenatedFile), (
            "stream volumes only come from a joined source"
        )
        return joined.volume_ranges

    def spool_from(
        self,
        start: int,
        budget: SpoolBudget,
        *,
        directory: Path | None = None,
    ) -> Path:
        """Copy the source from ``start`` to a new temp ``.rar``; the caller owns it.

        ``budget`` bounds the copy: a stream source's for ``unrar``, and a single
        archive's for ``unar`` (a stream, or a prefixed path). The caller checks the
        known total against it first. ``directory`` is where the file is made, the
        system temp directory if omitted.
        """
        fd, name = tempfile.mkstemp(suffix=".rar", dir=directory)
        path = Path(name)
        try:
            with os.fdopen(fd, "wb") as out:
                # From ``start``, so the temp holds the RAR alone and a program that
                # does not look past a prefix sees a plain RAR at byte 0. ``unrar``
                # skips a stub itself, so its path source is passed as is and only
                # a stream comes here; ``unar`` also sends a prefixed path source.
                view = self._shared_source().view(start)
                try:
                    # The budget stops the copy at the limit when the size checked
                    # before was not known, or was wrong. It reads in 1 MiB chunks,
                    # which keeps the SharedView lock acquisitions few.
                    budget.copy(view, out)
                finally:
                    view.close()
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return path

    def unar_path(self, sfx_offset: int) -> Path:
        """A path ``unar`` can open, in a directory that holds this archive alone.

        ``unar`` picks a volume set by file name: handed ``report2024.rar`` beside
        ``report2023.rar``, it reads the pair as one set and returns the neighbour's
        data. So ``unar`` never gets the caller's path. It gets a private directory
        holding exactly the volumes archivey found, under the names
        :func:`rar_volume_name` gives them; a single archive is ``archive.rar``
        there, with no name another file could continue.

        Each volume is linked, not copied (:func:`_link_file`). Where the system
        allows neither link, the volumes that could not be linked are copied through
        the reader's spool budget: their total is checked before the first byte, so a
        limit below it refuses the read and leaves no directory behind. That copy has
        no open-time cost note, because whether a link works is known only when it is
        tried; the notes cover only the copies known at open (a stream source, and a
        prefixed path source).

        A single stream source has no file to link, so it is copied once straight
        into that directory, within the spool budget.

        ``unar`` also does not look for a RAR after a prefix, whether that is an SFX
        stub or anything else; it reports an unknown format and writes nothing. A
        single prefixed archive is therefore copied once into that directory from
        where the RAR starts: :attr:`origin` plus ``sfx_offset``, the stub the
        parser skipped past. The caller refuses a prefixed multi-volume set first
        (``RarReader._unar_path_refusal``): every volume would need copying under
        its sibling name, and ``unrar`` reads that set in place.
        """
        start = self.origin + sfx_offset
        if self._unar_path is not None:
            return self._unar_path
        if start == 0 and self.stream_items:
            # Stream volumes are already written to a directory of their own, holding
            # the set and nothing else.
            return self.ensure_archive_path()
        # A path source's files are linked. A single stream source has none: it is
        # copied once, straight into the private directory, by the branch below, so
        # no temp copy of it is made first and then copied again.
        volumes = self.paths if start == 0 else []
        with self.lock:
            if self._unar_path is not None:
                return self._unar_path
            budget = None
            if not volumes:
                # Bounded like any other copy, and checked before the directory
                # exists when the size is known, as it is for a path.
                budget = self.budget("the archive from where the RAR starts")
                budget.check_total(self.unar_copy_size(sfx_offset))
            temp_dir = Path(tempfile.mkdtemp(prefix="archivey-unar-"))
            try:
                if budget is not None:
                    target = temp_dir / "archive.rar"
                    self.spool_from(start, budget, directory=temp_dir).replace(target)
                    self._unar_path = target
                else:
                    self._unar_path = self._link_volumes_for_unar(volumes, temp_dir)
            except BaseException:
                shutil.rmtree(temp_dir, ignore_errors=True)
                raise
            self._unar_dir = temp_dir
            return self._unar_path

    def _link_volumes_for_unar(self, volumes: list[Path], temp_dir: Path) -> Path:
        """Put ``volumes`` in ``temp_dir`` for ``unar``; return volume 1's path there.

        A lone archive is ``archive.rar``; a set takes its own naming scheme. A volume
        the system will not link is copied, within the spool budget (see
        :meth:`unar_path`).
        """
        if len(volumes) == 1:
            names = ["archive.rar"]
        else:
            names = [
                rar_volume_name("archive", number, old_numbering=self.old_numbering)
                for number in self.numbers_or_default()
            ]
        self._link_volumes(
            volumes,
            [temp_dir / name for name in names],
            "each volume the system would not link into a private directory",
        )
        return temp_dir / names[0]

    def _link_volumes(self, volumes: list[Path], dests: list[Path], what: str) -> None:
        """Link each of ``volumes`` to its ``dests`` path; copy the ones that will not link.

        Only the copies are charged to the spool budget, and their total is checked
        before the first byte, so a limit below it refuses the read with nothing
        copied. The caller removes the directory on failure.
        """
        unlinked: list[tuple[Path, Path]] = []
        for volume, dest in zip(volumes, dests, strict=True):
            try:
                _link_file(volume.absolute(), dest)
            except OSError:
                unlinked.append((volume, dest))
        if unlinked:
            budget = self.budget(what)
            budget.check_total(sum(volume.stat().st_size for volume, _ in unlinked))
            for volume, dest in unlinked:
                with volume.open("rb") as src, dest.open("wb") as out:
                    budget.copy(src, out)

    def discard_files(self) -> None:
        """Close the volume join and remove every copy and link; under :attr:`lock`.

        The caller holds the lock, so a copy still landing finishes first and is
        then removed. The caller's own files are never touched.
        """
        if self._owned_concat is not None:
            try:
                self._owned_concat.close()
            except OSError:
                pass
            self._owned_concat = None
        if self._temp_path is not None:
            try:
                self._temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._temp_path = None
        if self._unar_dir is not None:
            # Links, or copies where links are unavailable: removing them leaves
            # the caller's files alone.
            shutil.rmtree(self._unar_dir, ignore_errors=True)
            self._unar_dir = None
            self._unar_path = None
        if self._temp_dir is not None:
            # Single-stream copy (ensure_archive_path) owns _temp_path; stream
            # volumes (_materialize_stream_volumes) own _temp_dir. unlink vs
            # rmtree, so they are unwound separately.
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = None
