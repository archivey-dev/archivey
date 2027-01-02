"""The files a RAR reader hands ``unrar`` or ``unar``, and the spool budget for them.

``unrar`` and ``unar`` read only files, and find later volumes by name beside the
first. :class:`RarSpool` owns what that takes: the links and copies made so a program
reads exactly the volumes of :mod:`.volume_set`, the copy of a stream source, and the
one spool budget every copy of the reader is charged to (the synthetic archives of
:mod:`.synthetic` too). Its lock guards each check-then-write here and the reader's
synthetic-archive state, so close cannot unlink while a copy is still landing.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from pathlib import Path

from archivey.config import ArchiveyConfig, RarDecompressor
from archivey.internal.backends.rar.unrar import unrar_needs_staged_name
from archivey.internal.backends.rar.volume_set import RarVolumeSet
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.internal.source import ArchiveSource
from archivey.internal.spool import SpoolBudget
from archivey.internal.volumes import (
    next_rar_volume_name,
    rar_volume_name,
)
from archivey.types import ArchiveFormat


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
    """The files one RAR reader's programs read, made from its volume set, and the
    budget for them.

    Every file is made on the first read that needs it and removed by
    :meth:`discard_files`.
    """

    def __init__(
        self,
        *,
        source: ArchiveSource,
        volumes: RarVolumeSet,
        config: ArchiveyConfig,
        archive_name: str | None,
        decompressor: RarDecompressor,
        usage: ResourceUsageRecorder,
    ) -> None:
        self._source = source
        self._volumes = volumes
        self._config = config
        self._archive_name = archive_name
        self._decompressor = decompressor
        self._usage = usage
        # Volume files (explicit or discovered) that unrar would not find by name from
        # the first one (:meth:`choose_unrar_paths`), linked into a temp directory on
        # the first read that needs it.
        self._stage = False
        self._temp_path: Path | None = None
        self._temp_dir: Path | None = None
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
        paths = self._volumes.paths
        if not paths:
            return
        if (
            not any(unrar_needs_staged_name(path) for path in paths)
            and self._volumes.numbers is None
            and _unrar_finds_exactly(
                paths, is_volume=is_volume, old_numbering=self._volumes.old_numbering
            )
        ):
            self._archive_path = paths[0]
            return
        self._stage = True

    @property
    def in_place(self) -> bool:
        """Whether ``unrar`` can read the archive with no further copy of it: it is
        files, or the copies of a set of streams are already written."""
        if self._volumes.stream_items:
            return self._archive_path is not None
        return bool(self._volumes.paths)

    def unrar_path_for(self, volume_index: int) -> Path:
        """The volume ``unrar`` is pointed at to read a member whose header is in
        volume ``volume_index``.

        Volume 1, or the staged first volume, for a set with no gap. Past a gap it
        is the first volume of the member's run, under the staged names, which keep
        each volume's own number so ``unrar`` stops at the next gap.
        """
        path = self.ensure_archive_path()
        start = self._volumes.segment_start(volume_index)
        numbers = self._volumes.numbers
        if start is None or numbers is None or start == numbers[0]:
            return path
        return path.parent / rar_volume_name(
            "archive", start, old_numbering=self._volumes.old_numbering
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
            if self._volumes.stream_items:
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
            path = self.spool_from(self._volumes.origin, budget)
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
        shared state. Assignments to ``_archive_path`` / ``_temp_dir``
        are a different lock: the caller (:meth:`ensure_archive_path`) holds
        :attr:`lock` across this method so two concurrent opens cannot each copy
        and leave the loser's directory behind on ``close()``.
        """
        items = self._volumes.stream_items
        ranges = self._volumes.stream_volume_ranges()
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
                    "archive", index, old_numbering=self._volumes.old_numbering
                )
                # A file volume goes through the budget too, not ``shutil.copy2``:
                # its size was read when the set was joined, and a file that grew
                # since then must not carry the copy past the limit.
                if isinstance(item, Path):
                    with item.open("rb") as src, dest.open("wb") as out:
                        budget.copy(src, out)
                else:
                    start, size = ranges[index - 1]
                    view = self._volumes.shared.view(start, size)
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
            / rar_volume_name(
                "archive", number, old_numbering=self._volumes.old_numbering
            )
            for number in self._volumes.numbers_or_default()
        ]
        try:
            self._link_volumes(
                self._volumes.paths,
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

        ``sfx_offset`` is the stub the parser skipped past after the set's ``origin``.
        """
        size = self._volumes.shared.size
        if size is None:
            return None
        return max(size - self._volumes.origin - sfx_offset, 0)

    def copy_size(self) -> int | None:
        """Bytes the copy for ``unrar`` would write, or ``None`` when not known.

        Stream volumes copy every volume whole, and the joined source measured each
        one. A single stream copies from the origin to the end of the source.
        """
        if self._volumes.stream_items:
            return sum(size for _, size in self._volumes.stream_volume_ranges())
        source_size = self._volumes.shared.size
        if source_size is None:
            return None
        return max(source_size - self._volumes.origin, 0)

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
                view = self._volumes.shared.view(start)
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
        where the RAR starts: the set's ``origin`` plus ``sfx_offset``, the stub the
        parser skipped past. The caller refuses a prefixed multi-volume set first
        (``RarReader._unar_path_refusal``): every volume would need copying under
        its sibling name, and ``unrar`` reads that set in place.
        """
        start = self._volumes.origin + sfx_offset
        if self._unar_path is not None:
            return self._unar_path
        if start == 0 and self._volumes.stream_items:
            # Stream volumes are already written to a directory of their own, holding
            # the set and nothing else.
            return self.ensure_archive_path()
        # A path source's files are linked. A single stream source has none: it is
        # copied once, straight into the private directory, by the branch below, so
        # no temp copy of it is made first and then copied again.
        volumes = self._volumes.paths if start == 0 else []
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
                rar_volume_name(
                    "archive", number, old_numbering=self._volumes.old_numbering
                )
                for number in self._volumes.numbers_or_default()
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
        """Remove every copy and link; under :attr:`lock`.

        The caller holds the lock, so a copy still landing finishes first and is
        then removed. The caller's own files are never touched.
        """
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
