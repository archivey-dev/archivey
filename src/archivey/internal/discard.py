"""The staging folder of ``OnProblem.DISCARD``: the run extracts into a private folder
next to the caller's dest (or inside it, when dest exists), and the output is moved into
place once every member is written. Until then nothing is at its final path, and any
exception removes the folder.

``ExtractionCoordinator.run`` is the only user: it enters :func:`staged_for`, extracts
into ``Staged.root`` with the ``Staged`` set as ``_staged``, so that the paths in its
messages are the caller's, and calls :meth:`Staged.move_into_place` at the end.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import tempfile
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

from archivey.exceptions import ExtractionError
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.dry_run import remove_scratch
from archivey.internal.filters import resolve_or_raise_on_loop
from archivey.internal.long_paths import long_path, make_dirs, plain
from archivey.internal.spellings import TMP_PREFIX
from archivey.terminal import display_path
from archivey.types import ExtractionResult


def check_empty(dest: Path) -> None:
    """Refuse a ``dest`` that holds anything.

    The run can promise that a failure leaves nothing only where everything is its own:
    merged into a folder with other files, undoing it would mean telling the two apart,
    and under ``OverwritePolicy.REPLACE`` putting the replaced files back. A ``dest``
    that is missing, or is no directory, is ``_ensure_dest_root``'s to judge.
    """
    if not os.path.isdir(long_path(dest)):
        return
    with os.scandir(long_path(dest)) as entries:
        if next(entries, None) is None:
            return
    raise ExtractionError(
        f"Destination is not empty: {display_path(dest)}. on_problem='discard' needs "
        "a new or an empty folder, so that it can remove everything if a member fails."
    )


@dataclass(frozen=True)
class Staged:
    """Where the run extracts, and the caller's dest that each path stands for."""

    #: What the run gets as its dest: a folder with dest's own name inside the private
    #: folder, so that a link through ``../<dest>/`` resolves as it will in place.
    root: Path
    #: ``root`` with its symlinks resolved, as the run spells some of its paths.
    resolved_root: Path
    #: The caller's dest, as a run without staging spells the paths under it.
    shown_dest: Path
    #: Whether dest was there before the run. Its entries are then moved in one by one,
    #: which keeps the folder itself, with its owner and mode: a caller's temporary
    #: directory, a mount point or the current directory cannot be replaced.
    existed: bool

    def shown(self, path: Path) -> Path:
        """``path`` as the caller sees it: a staged path under their dest."""
        for root in (self.root, self.resolved_root):
            with contextlib.suppress(ValueError):
                return self.shown_dest / path.relative_to(root)
        return path

    def rebase_os_error(self, exc: OSError) -> None:
        """Point a filesystem error's file names at the caller's dest, in place."""
        for attr in ("filename", "filename2"):
            value = getattr(exc, attr, None)
            if isinstance(value, str):
                setattr(exc, attr, str(self.shown(Path(plain(value)))))

    def rebase_result(self, result: ExtractionResult) -> ExtractionResult:
        """``result`` with each path in it under the caller's dest."""

        def shown(path: Path | None) -> Path | None:
            return None if path is None else self.shown(path)

        return copy_with(
            result,
            path=shown(result.path),
            requested_path=shown(result.requested_path),
            collided_with=shown(result.collided_with),
        )

    def move_into_place(self) -> None:
        """Move the finished output to the caller's dest: one rename for a new dest,
        and one per top-level entry for an empty one. An entry that someone else put
        there meanwhile stops it (:func:`_move_to_free_name`). When a move fails, what
        was moved is moved back, to be removed with the rest."""
        if not self.existed:
            try:
                _move_to_free_name(self.root, self.shown_dest)
            except OSError as exc:
                if os.path.lexists(long_path(self.shown_dest)):
                    raise self._taken() from exc
                raise
            return
        private = self.root.parent.name
        with os.scandir(long_path(self.shown_dest)) as entries:
            if any(entry.name != private for entry in entries):
                raise self._taken()
        with os.scandir(long_path(self.root)) as entries:
            names = sorted(entry.name for entry in entries)
        moved: list[str] = []
        try:
            for name in names:
                _move_to_free_name(self.root / name, self.shown_dest / name)
                moved.append(name)
        except BaseException as exc:
            for name in moved:
                with contextlib.suppress(OSError):
                    _rename(self.shown_dest / name, self.root / name)
            if isinstance(exc, OSError) and os.path.lexists(
                long_path(self.shown_dest / names[len(moved)])
            ):
                raise self._taken() from exc
            raise

    def _taken(self) -> ExtractionError:
        return ExtractionError(
            "Something else was written to the destination during the extraction: "
            f"{display_path(self.shown_dest)}"
        )


def _move_to_free_name(source: Path, target: Path) -> None:
    """``_rename``, which raises when ``target`` exists.

    ``os.rename`` replaces a file on POSIX, so a file or symlink gets its new name as a
    hard link, which fails on a taken one, and then loses the old. A directory, and a
    file where the filesystem has no hard links, are renamed after a look at the name,
    and a writer can come in between. For a directory, only an empty one of the writer's
    can be lost then: a rename replaces neither a directory that holds anything nor a
    file.
    """
    if os.name != "nt" and not stat.S_ISDIR(os.lstat(source).st_mode):
        try:
            os.link(source, target, follow_symlinks=False)
        except FileExistsError:
            raise
        except (OSError, NotImplementedError):
            pass
        else:
            try:
                os.unlink(source)
            except BaseException:
                # The caller knows only of moves that finished, so this one is undone
                # here.
                with contextlib.suppress(OSError):
                    os.unlink(target)
                raise
            return
    if os.path.lexists(long_path(target)):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))
    _rename(source, target)


def _rename(source: Path, target: Path) -> None:
    """``os.rename``, also for a directory whose stored mode has no owner write bit:
    moving one to another parent changes its ``..`` entry, which needs that bit."""
    mode = os.lstat(long_path(source)).st_mode
    locked = stat.S_ISDIR(mode) and not mode & stat.S_IWUSR
    if locked:
        os.chmod(long_path(source), stat.S_IMODE(mode) | stat.S_IRWXU)
    try:
        os.rename(long_path(source), long_path(target))
    except BaseException:
        if locked:
            os.chmod(long_path(source), stat.S_IMODE(mode))
        raise
    if locked:
        os.chmod(long_path(target), stat.S_IMODE(mode))


@contextlib.contextmanager
def staged_for(dest: Path) -> Generator[Staged, None, None]:
    """A staging folder for ``dest``, on its filesystem, removed at the end with
    whatever was not moved out of it.

    ``dest`` is missing or an empty directory (``check_empty``). For a missing one the
    parents are created, and removed again if the output did not land.
    """
    existed = os.path.isdir(long_path(dest))
    parent = dest if existed else Path(os.path.abspath(dest)).parent
    made = [] if existed else make_dirs(parent)
    try:
        private = Path(
            plain(tempfile.mkdtemp(prefix=TMP_PREFIX, dir=os.fspath(long_path(parent))))
        )
        try:
            root = private / (resolve_or_raise_on_loop(dest).name or "dest")
            if existed:
                # Made here, with dest's mode, so the run treats it as it treats a
                # folder of the caller's: a ``./`` member changes neither its mode nor
                # its times, and its result says which mode it kept.
                os.mkdir(long_path(root))
                os.chmod(
                    long_path(root), stat.S_IMODE(os.stat(long_path(dest)).st_mode)
                )
            yield Staged(
                root=root,
                resolved_root=resolve_or_raise_on_loop(private) / root.name,
                shown_dest=dest,
                existed=existed,
            )
        finally:
            remove_scratch(private)
    except BaseException:
        # Only the folders this call made, and only while they are empty.
        for path in reversed(made):
            with contextlib.suppress(OSError):
                os.rmdir(long_path(path))
        raise
