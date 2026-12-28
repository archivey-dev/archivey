"""The directories one extraction run made, and the metadata that waits for them.

A run treats a directory it made differently from one the caller already had: landing
on the caller's is a merge, and the caller's keeps its mode and times. A member can
reach a directory under another spelling than the one that made it (through a symlink,
or a case variant on a case-insensitive filesystem), so "did this run make it" is
asked by where the directory physically is, not by its name.
:class:`RunDirectories` holds the two records that answer by place:

- Every directory the run wrote or created as a parent (``note``, ``is_ours``).
- Each DIRECTORY member's ownership, mode and times, which wait for the end of the
  run (``defer_metadata``): applied at once, a stored mode without owner write or
  search permission (``0o555``, ``0o644``) refused every member inside the directory
  to a non-root user, and each entry written inside moved the directory's mtime. GNU
  tar, bsdtar and Python's ``tarfile`` defer them the same way.

Both are keyed by ``RunPaths.physical_key``, which folds case and trims a trailing dot
or space under every policy, and hold under each key where each directory physically
is (``RunPaths.physical_path``). Where the folded key covers two directories (``X/``
beside ``x/`` on a case-sensitive filesystem), they are told apart on disk.
"""

from __future__ import annotations

import os
from pathlib import Path

from archivey.internal.long_paths import long_path
from archivey.internal.run_paths import RunPaths
from archivey.types import ArchiveMember

# A directory's identity on disk when it was written: device and inode.
_Identity = tuple[int, int]


class RunDirectories:
    """The directories a run made, and the directory metadata it has put off."""

    def __init__(self, paths: RunPaths) -> None:
        self._paths = paths
        # Every directory this run wrote or created: key -> where each physically is.
        self._made: dict[str, set[Path]] = {}
        # Deferred metadata: key -> where the directory physically is -> its identity
        # when it was written, the number of components in that physical path under
        # the destination (so a deeper directory sorts first, and the destination
        # itself last), and the transformed member. In each key, in the order they
        # were last written. Keyed by place, not identity: some filesystems report
        # inode 0 for every entry. By the physical path, not the spelled one: two
        # spellings through a symlink of the archive's share one entry, and the
        # metadata pass opens the directory through shallower directories only, which
        # it has not changed yet.
        self._pending: dict[str, dict[Path, tuple[_Identity, int, ArchiveMember]]] = {}

    def note(self, path: Path) -> None:
        """Record that this run wrote or created the directory at ``path``."""
        paths = self._paths
        self._made.setdefault(paths.physical_key(path), set()).add(
            paths.physical_path(path)
        )

    def made_any_like(self, path: Path) -> bool:
        """Whether the run made a directory under ``path``'s key at all. The cheap
        first answer: a run that made none there pays no ``lstat`` for ``is_ours``.
        A directory that was already in the destination is not recorded, even when a
        DIRECTORY member of this run merged into it."""
        return bool(self._made.get(self._paths.physical_key(path)))

    def is_ours(self, path: Path, st: os.stat_result) -> bool:
        """Whether the directory at ``path`` (``st`` its ``lstat``) is one this run
        wrote or created, under any spelling: through a caller's symlink
        (the same physical path), or a case variant on a case-insensitive filesystem
        under every policy (one recorded under the same key that is the same
        directory). Where the filesystem reports inode 0, a case variant cannot be
        told from another directory and is taken for the caller's, which keeps its
        mode."""
        paths = self._paths
        recorded = self._made.get(paths.physical_key(path))
        if not recorded:
            return False
        if paths.physical_path(path) in recorded:
            return True
        if st.st_ino == 0:
            return False
        for other in recorded:
            try:
                if os.path.samestat(st, os.lstat(long_path(other))):
                    return True
            except OSError:
                continue
        return False

    def defer_metadata(self, path: Path, member: ArchiveMember) -> None:
        """Keep ``member``'s ownership, mode and times for the directory just made at
        ``path`` until the run ends (``pending_deepest_first``)."""
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return
        paths = self._paths
        physical = paths.physical_path(path)
        depth = len(physical.relative_to(paths.dest).parts)
        pending = self._pending.setdefault(paths.physical_key(path), {})
        # Moved to the end, so where two spellings reach one directory (a case
        # variant), the member written last is applied last.
        pending.pop(physical, None)
        pending[physical] = ((st.st_dev, st.st_ino), depth, member)

    def drop_pending(self, path: Path) -> None:
        """Drop the deferred metadata of the directory at ``path``, which is being
        removed, under whichever spelling it was written.

        Found by key, under every policy: the entry at the same physical path is
        dropped, and so is one under a case variant that is gone from disk. A
        casefolded key also covers another directory on a case-sensitive filesystem
        (``X/`` beside ``x/``); that one is still there, and keeps its entry."""
        paths = self._paths
        key = paths.physical_key(path)
        pending = self._pending.get(key)
        if not pending:
            return
        physical = paths.physical_path(path)
        for other in list(pending):
            if other == physical or not os.path.lexists(long_path(other)):
                del pending[other]
        if not pending:
            del self._pending[key]

    def hand_pending_to(self, path: Path, member: ArchiveMember) -> None:
        """Make the deferred metadata of the directory at ``path`` that of ``member``.
        A directory with none waiting is the caller's, and keeps its own."""
        paths = self._paths
        pending = self._pending.get(paths.physical_key(path), {})
        physical = paths.physical_path(path)
        if physical in pending:
            identity, depth, _ = pending[physical]
            pending[physical] = (identity, depth, member)

    def pending_deepest_first(self) -> list[tuple[Path, _Identity, ArchiveMember]]:
        """The deferred metadata, deepest directory first: where the directory is, its
        identity when it was written, and the member. In that order a parent's mode
        never stops the caller from reaching a directory inside it."""
        entries = [item for by_key in self._pending.values() for item in by_key.items()]
        entries.sort(key=lambda item: item[1][1], reverse=True)
        return [(path, identity, member) for path, (identity, _, member) in entries]

    def clear_pending(self) -> None:
        """Forget the deferred metadata, once it has been applied."""
        self._pending.clear()
