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

#: What a system or a filesystem without an exclusive rename answers. ``EPERM`` is how
#: some sandboxes refuse a system call they don't know; where it means that the move
#: itself is not allowed, the plain rename raises it again.
_NO_EXCLUSIVE_RENAME = frozenset(
    {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM}
)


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
    #: The caller's dest, absolute, so that the output lands in the folder that was
    #: checked when a callback changes the current directory. A ``..`` in it is kept.
    dest: Path
    #: The caller's dest, as a run without staging spells the paths under it.
    shown_dest: Path
    #: Whether dest was there before the run. Its entries are then moved in one by one,
    #: which keeps the folder itself, with its owner and mode: a caller's temporary
    #: directory, a mount point or the current directory cannot be replaced.
    existed: bool

    def shown(self, path: Path) -> Path:
        """``path`` as the caller sees it: a staged path, or one under the absolute
        spelling of their dest, under the dest they gave."""
        for root in (self.root, self.resolved_root, self.dest):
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
                _move_to_free_name(self.root, self.dest)
            except FileExistsError as exc:
                raise self._taken() from exc
            return
        private = self.root.parent.name
        with os.scandir(long_path(self.dest)) as entries:
            if any(entry.name != private for entry in entries):
                raise self._taken()
        with os.scandir(long_path(self.root)) as entries:
            names = sorted(entry.name for entry in entries)
        moved: list[str] = []
        try:
            for name in names:
                _move_to_free_name(self.root / name, self.dest / name)
                moved.append(name)
        except BaseException as exc:
            for name in moved:
                with contextlib.suppress(OSError):
                    _move_back(self.dest / name, self.root / name)
            if isinstance(exc, FileExistsError):
                raise self._taken() from exc
            raise

    def _taken(self) -> ExtractionError:
        return ExtractionError(
            "Something else was written to the destination during the extraction: "
            f"{display_path(self.shown_dest)}"
        )


def _move_to_free_name(source: Path, target: Path) -> None:
    """Rename ``source`` to ``target``, or raise ``FileExistsError`` when ``target`` is
    taken. After any exception, ``target`` is not this call's, unless undoing the move
    failed too.

    A directory whose stored mode has no owner write bit gets one for the move, which
    changes its ``..`` entry, and its own mode back afterwards.
    """
    if (
        os.name != "nt"
        and not stat.S_ISDIR(os.lstat(source).st_mode)
        and _move_by_hard_link(source, target)
    ):
        return
    mode = _unlock(source)
    _rename_to_free_name(source, target)
    if mode is None:
        return
    try:
        os.chmod(long_path(target), mode)
    except BaseException:
        # The caller knows only of moves that finished, so this one is undone here.
        with contextlib.suppress(OSError):
            os.rename(long_path(target), long_path(source))
        raise


def _move_by_hard_link(source: Path, target: Path) -> bool:
    """Give a file or symlink its new name as a hard link, which fails on a taken one,
    and then remove the old name. ``False``, with nothing changed, where the filesystem
    makes no such link."""
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        raise
    except (OSError, NotImplementedError):
        return False
    try:
        os.unlink(source)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(target)
        raise
    return True


def _rename_to_free_name(source: Path, target: Path) -> None:
    """``os.rename``, which raises ``FileExistsError`` when ``target`` is taken.

    Windows refuses a taken name, and Linux and macOS have a call that does. Elsewhere,
    and on a filesystem without that call, the name is looked at first, and a writer can
    come in between: a rename then replaces a file with a file, and an empty directory
    with a directory, and nothing else.
    """
    if os.name != "nt":
        # Imported here: it loads the C library, which only this value needs.
        from archivey.internal.writing.exclusive_rename import rename_exclusive

        try:
            rename_exclusive(os.fspath(source), os.fspath(target))
        except OSError as exc:
            if exc.errno not in _NO_EXCLUSIVE_RENAME:
                raise
        else:
            return
    try:
        if not os.path.lexists(long_path(target)):
            os.rename(long_path(source), long_path(target))
            return
    except OSError:
        if not os.path.lexists(long_path(target)):
            raise
    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))


def _move_back(source: Path, target: Path) -> None:
    """Undo a move into the private folder, where a directory's mode no longer matters:
    it is removed next."""
    _unlock(source)
    os.rename(long_path(source), long_path(target))


def _unlock(path: Path) -> int | None:
    """Make a directory without the owner's write bit movable, and return the mode it
    had. ``None`` when nothing had to change."""
    mode = os.lstat(long_path(path)).st_mode
    if not stat.S_ISDIR(mode) or mode & stat.S_IWUSR:
        return None
    os.chmod(long_path(path), stat.S_IMODE(mode) | stat.S_IRWXU)
    return stat.S_IMODE(mode)


@contextlib.contextmanager
def staged_for(dest: Path) -> Generator[Staged, None, None]:
    """A staging folder for ``dest``, on its filesystem, removed at the end with
    whatever was not moved out of it.

    ``dest`` is missing or an empty directory (``check_empty``). For a missing one the
    parents are created, and removed again if the output did not land.
    """
    # Absolute, for a callback that changes the current directory, but with each ``..``
    # kept: the system resolves one after the symlink in front of it.
    absolute = dest.absolute()
    existed = os.path.isdir(long_path(dest))
    made: list[str] = []
    try:
        parent = absolute if existed else absolute.parent
        if not existed:
            make_dirs(parent, made=made)
        # ``mkdtemp`` returns a path with each ``..`` collapsed, so only its last part
        # is used.
        name = os.path.basename(
            tempfile.mkdtemp(prefix=TMP_PREFIX, dir=os.fspath(long_path(parent)))
        )
        private = parent / name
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
                dest=absolute,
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
