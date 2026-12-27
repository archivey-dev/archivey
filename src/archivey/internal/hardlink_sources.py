"""Which paths on disk hold each hardlink source's content.

A hard link in an archive names another member, its source. To extract it, the run links
against a path where it wrote that source's content, so it keeps, per source, the paths
that hold the content now. :class:`HardlinkSources` is that record and its rules:

- A path holds one file, so it belongs to one source at a time (``record``).
- Once another member goes to a path, the path is forgotten as a source (``forget``): a
  link made against it would get the wrong bytes.
- A path can be replaced without ``forget`` seeing it, under another spelling of the
  same entry. The file's identity is kept with each path to find that out
  (``is_current``, ``drop_replaced``).
- A hard link whose source has no copy on disk lands as an empty placeholder that a
  second pass fills (:class:`HeldLink`). The placeholder's name is recorded as a
  source path, and the first thing that replaces it ends the placeholder.
- The bytes of a file a later copy of its name superseded count toward the byte cap
  only while some path still holds them (``supersede``).
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from archivey.internal.bomb_tracker import BombTracker
from archivey.internal.long_paths import long_path
from archivey.types import ArchiveMember


@dataclass
class HeldLink:
    """A selected hardlink the first pass made as a placeholder: an empty file at its
    place in archive order, which the second pass fills
    (``ExtractionCoordinator._fill_held_sources``).

    ``transformed`` is the policy/filter-transformed copy from the first pass: it
    supplies the on-disk identity (mode, timestamps) when the source's content lands at
    this link's path (see ``dev-docs/topics/extraction.md`` §4). ``path`` is the name it
    landed on, as the run records it (``HardlinkSources``), ``physical`` where that is,
    its parents resolved, and ``identity`` the file's ``(st_dev, st_ino)``. ``live``
    turns False once anything else goes to ``path`` (``HardlinkSources.forget``). The
    second pass fills the name only while it is live and still holds that file
    (``is_placeholder_file``), so a later member that replaced it, or replaced a
    caller's symlink on its way, keeps what it put there. One found stale only because
    ``path`` stopped reaching it (a directory on the way became a file) stays live but
    leaves the map of placeholders (``HardlinkSources.forget_stale``): from then on the
    identity-and-empty check alone guards its fill. ``spelled_from`` is ``transformed``
    before its disk spelling, when that differs, so an error names it as the first pass
    would (``extraction._MemberState.spelled_from``).
    """

    result_index: int
    source_id: int
    original: ArchiveMember
    transformed: ArchiveMember
    path: Path
    physical: Path
    identity: tuple[int, int]
    spelled_from: ArchiveMember | None = None
    live: bool = True

    def is_placeholder_file(self) -> bool:
        """Whether ``physical`` is the empty file made as this link's placeholder."""
        try:
            st = os.lstat(long_path(self.physical))
        except OSError:
            return False
        return (
            stat.S_ISREG(st.st_mode)
            and (st.st_dev, st.st_ino) == self.identity
            and st.st_size == 0
        )


@dataclass
class _SupersededBytes:
    """The size of a superseded FILE's content, and whether it counts toward the byte
    cap (``HardlinkSources.supersede``)."""

    size: int
    counted: bool


class HardlinkSources:
    """One run's record of where each hardlink source's content is on disk. See the
    module docstring."""

    def __init__(self, tracker: BombTracker) -> None:
        """``tracker`` is the run's bomb tracker: superseded bytes are refunded to it
        and counted again as the paths holding them go and come."""
        self._tracker = tracker
        # Source member id -> the on-disk paths holding that source's content, oldest
        # first. A dict used as an ordered set: a hardlink checks and drops a path in
        # constant time, so an archive of many links to one file stays linear. Each
        # value is the key's spelling: a Windows path compares case-insensitively, so
        # the key found can be a case variant (``extraction._recorded_as_spelled``).
        self._paths: dict[int, dict[Path, str]] = {}
        # The reverse of ``_paths``: path -> the one source whose content it holds,
        # so forgetting a path is one lookup however many sources the run has.
        self._source_of: dict[Path, int] = {}
        # Path -> ``(st_dev, st_ino)`` of the file recorded there, where the
        # filesystem reports an inode: a later member can replace that file under
        # another spelling (a case variant on a case-insensitive filesystem), which
        # ``forget``, keyed by spelling, does not see (``drop_replaced``).
        self._identity: dict[Path, tuple[int, int]] = {}
        # Path -> the source it held when it was forgotten, until it is recorded
        # again. A replaced or parked path is forgotten before the Windows read-only
        # clear looks for its other names, and those names are still on this source.
        self._forgotten: dict[Path, int] = {}
        # Source member id -> the bytes of a FILE a take-back superseded, and whether
        # they count toward the byte cap now: while a path of ``_paths`` holds them.
        # The last one going refunds them (``forget``), and a hard link that adopts
        # the parked file counts them again (``record``).
        self._superseded: dict[int, _SupersededBytes] = {}
        # Each placeholder name, as recorded in ``_paths``, -> its link, so the first
        # thing that replaces it marks the link no longer live. A placeholder whose
        # name stopped reaching it leaves this map but stays live while its file is
        # intact (``forget_stale``); ``HeldLink.is_placeholder_file`` alone guards it.
        self._placeholder_at: dict[Path, HeldLink] = {}

    def has_path(self, source_id: int) -> bool:
        """Whether any recorded path holds ``source_id``'s content."""
        return source_id in self._paths

    def paths_of(self, source_id: int) -> MappingProxyType[Path, str]:
        """The paths holding ``source_id``'s content, oldest first, each with its
        spelling. A read-only view of the record, not a copy: it follows the next
        change, and a fan-out of many links to one file stays linear."""
        paths = self._paths.get(source_id)
        return MappingProxyType(paths if paths is not None else {})

    def all_paths(self) -> Iterator[Path]:
        """Every recorded path, of every source."""
        return (path for paths in self._paths.values() for path in paths)

    def source_at(self, path: Path) -> int | None:
        """The source whose content ``path`` holds, or ``None``."""
        return self._source_of.get(path)

    def forgotten_source_at(self, path: Path) -> int | None:
        """The source ``path`` held when it was forgotten, until it is recorded
        again."""
        return self._forgotten.get(path)

    def note_placeholder(self, link: HeldLink) -> None:
        """``link.path``, already recorded as a source path, is ``link``'s
        placeholder."""
        self._placeholder_at[link.path] = link

    def supersede(self, source_id: int, size: int, *, counted: bool) -> None:
        """A later copy of its name superseded the FILE ``source_id``, of ``size``
        bytes. ``counted`` says whether they still count toward the byte cap."""
        self._superseded[source_id] = _SupersededBytes(size, counted)

    def drop_superseded(self, source_id: int) -> None:
        """Stop keeping ``source_id``'s superseded bytes: they are counted again when
        its content is next written."""
        self._superseded.pop(source_id, None)

    def record(self, source_id: int, path: Path) -> None:
        """Record ``path`` as the newest on-disk path holding ``source_id``'s content.

        A path holds one file, so it belongs to one source: recorded again, it moves
        to the newest place, and recorded under another source, it leaves the first.
        The bytes of a superseded source that had stopped counting toward the byte cap
        count again, as ``path`` keeps them on disk (``supersede``).
        """
        superseded = self._superseded.get(source_id)
        if superseded is not None and not superseded.counted:
            self._tracker.recount(superseded.size)
            superseded.counted = True
        if self._source_of.get(path, source_id) != source_id:
            self.forget(path)
        paths = self._paths.setdefault(source_id, {})
        paths.pop(path, None)
        paths[path] = os.fspath(path)
        self._source_of[path] = source_id
        self._forgotten.pop(path, None)
        try:
            st = os.lstat(long_path(path))
        except OSError:
            st = None
        if st is not None and st.st_ino:
            self._identity[path] = (st.st_dev, st.st_ino)
        else:
            self._identity.pop(path, None)

    def forget(self, path: Path) -> None:
        """Stop offering ``path`` as a hardlink source: something else is going there.

        ``_paths`` records where each source member's content was written, and a
        later hardlink to that member is made against it. Once another member replaces
        the entry at that path, it holds that member's content (or is a symlink that
        ``os.link`` would follow), so a link made against it would get the wrong bytes.
        A source left with no path is re-read by the second pass where the source is
        seekable, as an excluded one is. When it held the content of a superseded
        FILE, that content is off the disk now, and stops counting toward the byte cap
        (``supersede``).
        """
        placeholder = self._placeholder_at.pop(path, None)
        if placeholder is not None:
            placeholder.live = False
        self._identity.pop(path, None)
        source_id = self._source_of.pop(path, None)
        if source_id is None:
            return
        self._forgotten[path] = source_id
        paths = self._paths[source_id]
        del paths[path]
        if paths:
            return
        del self._paths[source_id]
        superseded = self._superseded.get(source_id)
        if superseded is not None and superseded.counted:
            superseded.counted = False
            self._tracker.refund(superseded.size, entry=False)

    def drop_replaced(self, source_id: int) -> None:
        """Forget the newest paths of ``source_id`` whose file a later member replaced
        without ``forget`` seeing it: under another spelling of the same
        entry, as ``a`` replaces ``A`` on a case-insensitive filesystem. Such a path now
        holds another member's bytes, or a directory.

        Walks newest first, the order ``ExtractionCoordinator._place_link`` tries, and
        stops at the first path that still holds the recorded file: a fan-out of n links
        to one source checks one path per link, not n. A source left with no path takes
        the route of one not on disk. ``ExtractionCoordinator._place_link`` checks each
        older path it reaches the same way."""
        paths = self._paths.get(source_id)
        if not paths:
            return
        stale: list[Path] = []
        for path in reversed(paths):
            if self.is_current(path):
                break
            stale.append(path)
        for path in stale:
            self.forget_stale(path)

    def forget_stale(self, path: Path) -> None:
        """Forget ``path`` as a source path once ``is_current`` finds it
        stale. A placeholder made there stays to be filled while its own file is still
        in place: its spelling can stop reaching it (a directory on the way became a
        file) with the file left where it was made. One replaced under another
        spelling fails ``HeldLink.is_placeholder_file`` and is not filled."""
        placeholder = self._placeholder_at.get(path)
        source_id = self._source_of.get(path)
        if source_id is not None:
            # The file may still be on disk where ``path`` no longer leads, so bytes
            # of it that count toward the byte cap go on counting.
            self._superseded.pop(source_id, None)
        self.forget(path)
        if placeholder is not None and placeholder.is_placeholder_file():
            placeholder.live = True

    def is_current(self, path: Path) -> bool:
        """Whether ``path`` is still the regular file ``record`` recorded.
        Where the filesystem reports inode 0 a replaced file cannot be told from the
        recorded one, so a regular file there counts as current."""
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        identity = self._identity.get(path)
        return identity is None or (st.st_dev, st.st_ino) == identity
