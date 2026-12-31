"""Where each path of an extraction run physically is, and which paths go through a
symlink the run made.

A member's path is spelled by the archive, but two spellings can reach one file: a
symlink the caller had in the destination, a case variant, a name Windows trims. Every
record a run keeps is by where an entry physically is, so :class:`RunPaths` answers that
for the coordinator (``physical_path``, ``physical_key``), and caches the answer per
parent directory until a symlink changes (``resolutions_changed``).

The same object keeps the symlinks the run itself created. A member whose path goes
through one is refused (``goes_through_run_link``): its place on disk would be chosen by
a link the archive made, not by its name and the caller's destination.

The two belong together because a change of symlink makes the cached answers of both
stale, and the coordinator reports each change in one place (``resolutions_changed``).
Each such call also forgets the known folders, the ones a member was already let into
(``note_folder``):

- A symlink replaced or removed drops every cached answer: the parent resolutions,
  the spellings' folders, the through-a-run-link answers and the caller symlink walks.
- A symlink created at a free name drops the parent resolutions only
  (``created=True``). The through-a-run-link answers are cached for names that were on
  disk, which a new name does not change. Recording the new link
  (``record_run_symlink``) then drops them, and the caller symlink walks, only when a
  caller's symlink had looked that name up.
"""

from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path

from archivey.internal.filters import collision_key, resolve_or_raise_on_loop
from archivey.internal.link_watch import LinkWatch
from archivey.internal.long_paths import long_path
from archivey.internal.spellings import KnownFolder, Spellings, entry_at
from archivey.internal.windows_reparse import is_link
from archivey.types import ExtractionPolicy


class RunPaths:
    """One run's physical paths and the symlinks it created. See the module
    docstring."""

    def __init__(self, dest: Path, dest_root: Path, links: LinkWatch) -> None:
        """``dest`` is the destination as given and ``dest_root`` as resolved.
        ``links`` is the run's symlink watch, asked whether a caller's symlink
        resolves through a link of the run."""
        self.dest = dest
        self.dest_root = dest_root
        # The string a ``dest / name`` join puts before ``name``: built by pathlib's
        # own join, so it agrees with pathlib's spelling (``""`` for ``Path(".")``,
        # ``"/"`` for the root, ``"C:"`` for a drive).
        self.dest_prefix = os.fspath(dest / "_")[:-1]
        # The parent of a member at the top of the destination, as ``os.path.split``
        # spells it: ``""`` for ``Path(".")``.
        self.dest_as_parent = os.path.dirname(self.dest_prefix)
        # The one spelling the run uses for each entry the disk keeps under several.
        self.spellings = Spellings(self.dest_prefix, self.dest_as_parent)
        self._links = links
        # Every symlink this run created, by ``(st_dev, st_ino)`` -> where it
        # physically is. The place tells whether the link is still there: once it is
        # gone, a symlink of the caller's that a dry run copies in can get its inode
        # number (``is_run_link_entry``). A link kept as stored under TRUSTED is here
        # too. Where the filesystem reports inode 0, the link's ``physical_key`` goes
        # in ``_run_symlink_keys`` instead.
        self._run_symlinks: dict[tuple[int, int], Path] = {}
        self._run_symlink_keys: set[str] = set()
        # Parent directory (as spelled) -> whether its path goes through one of
        # ``_run_symlinks``, on its own components or in the resolution of a caller's
        # symlink. Cleared when a link or directory is replaced or removed, with
        # ``_resolved_parents`` (``resolutions_changed``). A run link made at a name
        # such a resolution looked up clears it alone (``record_run_symlink``).
        self._through_run_link: dict[str, bool] = {}
        # Whether the run removed or replaced a symlink or a folder, so that a path it
        # wrote through may lead elsewhere now (``resolutions_changed``).
        self.ways_changed = False
        # ``physical_rel``'s resolved parents, as spelled -> relative to the root with
        # a trailing ``/`` (``""`` for the root itself).
        self._resolved_parents: dict[str, str] = {}
        # The last path ``physical_rel`` answered for, and its answer: a member asks
        # for its own destination several times. Reset with ``_resolved_parents``.
        self._resolved_last: tuple[Path | None, str] = (None, "")
        # The last path found to be where its spelling says (``settle_spelling`` in a
        # known folder), and the last one ``collision_key`` answered for, with its key.
        self._itself: Path | None = None
        self._key_last: tuple[Path | None, str] = (None, "")

    def has_run_symlinks(self) -> bool:
        """Whether this run has created any symlink."""
        return bool(self._run_symlinks or self._run_symlink_keys)

    def rel_name(self, path: Path) -> str:
        """``path`` relative to the extraction root, as written, for messages."""
        return path.relative_to(self.dest).as_posix()

    def settle_spelling(self, path: Path) -> Path:
        """``path`` with each name in the spelling this run uses for that entry, where
        the disk keeps one entry under several (``Spellings``).

        In a known folder only the last name is left to settle, and a plain one that
        nothing there folds to is as it should be."""
        text = os.fspath(path)
        cut = text.rfind("/") + 1
        folder = self.spellings.known.get(text[:cut])
        if folder is not None and self.spellings.settled_in(folder, text[cut:]):
            self._resolved_last = (path, text[len(self.dest_prefix) :])
            self._itself = path
            return path
        return self.spellings.settle(path, self.physical_folder)

    def note_folder(self, parent: Path) -> None:
        """Record ``parent``, a real directory that a member was just let into, as a
        known folder (``KnownFolder``), when its place is where its spelling says.
        POSIX only: Windows also keeps folders under names that the spelling does not
        show (8.3 short names), and finds them by a costlier look-up."""
        if os.name == "nt":
            return
        text = os.fspath(parent)
        at_top = text == self.dest_as_parent or parent == self.dest
        spelled = self.dest_prefix if at_top else text + "/"
        known = self.spellings.known
        if spelled in known:
            return
        if self.physical_folder(self.dest_as_parent if at_top else text) != spelled:
            return
        root = os.fspath(self.dest_root)
        place, above = root, []
        for part in spelled[len(self.dest_prefix) :].split("/")[:-1]:
            place = os.path.join(place, part)
            above.append(place)
        try:
            st = os.lstat(long_path(place))
        except OSError:
            return
        if stat.S_ISDIR(st.st_mode) and st.st_ino:
            known[spelled] = KnownFolder(
                place,
                (st.st_dev, st.st_ino),
                self.spellings.names_in(spelled),
                tuple(above[:-1]),
            )

    def known_folder_of(self, name: str) -> str | None:
        """The folder of the member name ``name`` as its path starts (``dest/a/`` for
        ``a/f``), when it is a known folder and still there; else ``None``. A member
        in it is inside the destination, with no symlink on its way."""
        spelled = self.dest_prefix + name[: name.rfind("/") + 1]
        known = self.spellings.known
        folder = known.get(spelled)
        if folder is None:
            return None
        if folder.is_there():
            return spelled
        # Something outside the run took it away, so nothing about it is known.
        del known[spelled]
        return None

    def physical_rel(self, path: Path) -> str | None:
        """Where ``path`` is, relative to the destination root and ``/``-separated, with
        its parent resolved; ``None`` when that parent does not resolve inside the root.

        It runs several times per member, so it works on strings and caches each
        parent's answer, and the last path's, until a symlink changes
        (``resolutions_changed``)."""
        if path is self._resolved_last[0]:
            return self._resolved_last[1]
        parent, name = os.path.split(os.fspath(path))
        rel_parent = self._resolved_parent(parent)
        if rel_parent is None:
            return None
        rel = rel_parent + name
        self._resolved_last = (path, rel)
        return rel

    def _resolved_parent(self, parent: str) -> str | None:
        """Where the directory ``parent`` is relative to the root, with a trailing
        ``/`` unless it is the root, or ``None`` when that is not inside it."""
        rel = self._resolved_parents.get(parent)
        if rel is None:
            rel = self._extend_resolved_parent(parent)
        if rel is None:
            rel = self._resolve_parent(parent)
        return rel

    def _resolve_parent(self, parent: str) -> str | None:
        """``physical_rel``'s answer for the directory ``parent``, by the full
        resolution, cached when it is inside the root. It is in the spelling this run
        uses (``settle_spelling``): the caller's ``s -> B`` leads to the folder a
        member names ``b``."""
        root = os.fspath(self.dest_root)
        try:
            resolved = os.fspath(resolve_or_raise_on_loop(Path(parent)))
        except OSError:
            return None
        prefix = root if root.endswith(os.sep) else root + os.sep
        if os.path.normcase(resolved) == os.path.normcase(root):
            rel_parent = ""
        elif os.path.normcase(resolved).startswith(os.path.normcase(prefix)):
            dest_prefix = self.dest_prefix
            place = self.settle_spelling(Path(dest_prefix + resolved[len(prefix) :]))
            rel_parent = os.fspath(place)[len(dest_prefix) :].replace(os.sep, "/") + "/"
        else:
            return None
        self._resolved_parents[parent] = rel_parent
        return rel_parent

    def _extend_resolved_parent(self, parent: str) -> str | None:
        """``physical_rel``'s answer for the directory ``parent`` from the nearest
        directory above it with a cached answer, with one ``lstat`` per level between
        them; ``None`` when that needs the full resolution.

        Resolving each directory of a deep chain from the root would cost one
        ``lstat`` per level, the depth squared for the chain (about 20 s for a member
        1500 levels deep). A last component that is not a symlink adds itself
        to its parent's resolution, as the full walk does (a missing one is kept as a
        name there too), and follows no link, so a loop is counted as before. POSIX
        only: on Windows the resolution also takes the spelling the volume stores."""
        if os.name == "nt":
            return None
        resolved_parents = self._resolved_parents
        top = self.dest_as_parent
        # ``parent`` and the directories above it with no answer yet, nearest first.
        unknown: list[tuple[str, str]] = []
        directory = parent
        while (rel := resolved_parents.get(directory)) is None:
            if directory == top:
                # The walk up ends at the destination at the latest.
                # ``ExtractionCoordinator._fixed_dest`` keeps a member from moving it;
                # it is still resolved here, once per link change, so that no answer in
                # the cache is an assumption.
                rel = self._resolve_parent(top)
                if rel is None:
                    return None
                break
            head, last = os.path.split(directory)
            if last in ("", ".", ".."):
                return None
            unknown.append((directory, last))
            directory = head
        root = os.fspath(self.dest_root)
        for directory, last in reversed(unknown):
            try:
                # Without a trailing "/", which would follow a symlink at ``last``.
                mode = os.lstat(long_path(os.path.join(root, rel + last))).st_mode
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError:
                return None
            else:
                if stat.S_ISLNK(mode):
                    return None
            rel = f"{rel}{last}/"
            resolved_parents[directory] = rel
        return rel

    def physical_folder(self, folder: str) -> str:
        """Where the folder ``folder`` is, as ``physical_rel`` says it for a name in
        it; ``folder`` itself when it does not resolve inside the root."""
        rel = self._resolved_parent(folder)
        return folder if rel is None else self.dest_prefix + rel

    def physical_path(self, path: Path) -> Path:
        """Where ``path`` is, under the destination as given, with its parent
        resolved (``physical_rel``); ``path`` itself when that parent does not resolve
        inside the root."""
        if path is self._itself:
            return path
        rel = self.physical_rel(path)
        if rel is None:
            return path
        prefix = self.dest_prefix
        if os.fspath(path) == prefix + rel.replace("/", os.sep):
            # The common case, a parent that resolves to itself: ``path`` is already
            # that path, and a join would only build an equal one (a few microseconds).
            return path
        return self.dest / rel

    def past_replaced_link(self, path: Path) -> Path:
        """Where a member that replaces the entry at ``path`` ends up: ``path``, unless
        that entry is a symlink of the caller's which ``path`` itself leads through.
        With ``a -> .``, ``a/a`` is the link ``a``: once the member has replaced it,
        ``a/a`` leads nowhere, and the member is at ``a``.

        A later member under the replaced name is resolved against the disk as it is
        then. It does not follow the member, as members of a folder that RENAME moved
        do: after the directory ``a/a/``, ``a/a/x`` makes a folder ``a`` in it. Where
        the filesystem gives no inode numbers the link is not recognized
        (``entry_at``), and the answer is ``path``."""
        physical = self.physical_path(path)
        if physical is path:
            return path
        try:
            if not is_link(physical, os.lstat(long_path(physical))):
                return path
        except (OSError, ValueError):
            return path
        is_replaced = entry_at(physical)
        for folder in path.parents:
            if folder == self.dest:
                break
            with contextlib.suppress(OSError):
                if is_replaced(
                    os.fspath(folder), os.lstat(long_path(folder))
                ) or self._links.caller_link_reaches(folder, is_replaced):
                    return physical
        return path

    def collision_key(self, path: Path, policy: ExtractionPolicy) -> str:
        """``ExtractionCoordinator._collision_key`` of ``path``. A member asks for its
        own twice, so the last answer is kept."""
        if path is self._key_last[0]:
            return self._key_last[1]
        rel = self.physical_rel(path)
        if rel is None:
            rel = self.rel_name(path)
        key = collision_key(rel, policy)
        self._key_last = (path, key)
        return key

    def physical_key(self, path: Path) -> str:
        """The key of the directory at ``path`` in the two maps of ``RunDirectories``:
        where it physically is, with case and Unicode normalization folded and a
        trailing dot or space trimmed under every policy.

        ``ExtractionCoordinator._collision_key`` folds only under ``STRICT`` and
        ``STANDARD``, because it decides which member's result a name reaches. These
        two maps ask whether a directory is one this run made, which does not depend on
        how the archive spelled it: on a case-insensitive filesystem ``D/`` and ``d/``
        are one directory under ``TRUSTED`` too, as ``d.`` and ``d`` are on Windows.
        Where the folded key covers two directories (``X/`` beside ``x/`` on a
        case-sensitive filesystem), the readers tell them apart on disk.
        """
        rel = self.physical_rel(path)
        if rel is None:
            rel = self.rel_name(path)
        return collision_key(rel, ExtractionPolicy.STANDARD)

    def resolutions_changed(self, *, created: bool = False) -> None:
        """Forget the cached parent resolutions: a symlink was created or removed.
        A symlink created at a free name changes no ``_through_run_link`` answer for
        a name it caches, which is on disk; it can change the answer for a caller's
        symlink whose resolution passed that free name, which
        ``record_run_symlink`` checks once the link is recorded."""
        self._resolved_parents.clear()
        self._resolved_last = (None, "")
        self._itself = None
        self._key_last = (None, "")
        self.spellings.known.clear()
        if not created:
            self.ways_changed = True
            self.spellings.forget_folders()
            self._through_run_link.clear()
            self._links.forget_caller_walks()

    def record_run_symlink(self, path: Path) -> None:
        """Record the symlink this run just created at ``path``
        (``ExtractionCoordinator._refuse_through_run_link``)."""
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return
        if st.st_ino:
            self._run_symlinks[st.st_dev, st.st_ino] = self.physical_path(path)
        else:
            self._run_symlink_keys.add(self.physical_key(path))
        # Only a name that is on disk is cached (``goes_through_run_link``), and a
        # new link's name held nothing, or what it held was removed first. A file's
        # name has no cached answer, and every other removal this run makes clears
        # the cache through ``resolutions_changed``: a link it replaces or removes,
        # and a directory it replaces, takes back or removes for an anti-item. What
        # changes is the answer for a caller's symlink whose resolution looked up
        # this name: caller ``c -> s/sub``, then the run's ``s -> e``.
        if self._links.caller_walk_moved(path):
            self._through_run_link.clear()
            self._links.forget_caller_walks()

    def goes_through_run_link(self, parent: str) -> bool:
        """Whether the directory ``parent`` (as spelled under the destination) is, or
        is under, a symlink this run created, or a caller's symlink that resolves
        through one (``_is_run_symlink``). A loop, not recursion: a name can be
        thousands of components deep.

        Cached per directory or link on disk, so each costs one ``lstat`` (and a
        caller's symlink one walk) until one is removed or replaced
        (``resolutions_changed``), or a run link is made at a name a caller's
        symlink's walk looked up (``record_run_symlink``). Any other name is not
        cached: a later member may make a link there."""
        cache = self._through_run_link
        dest = os.fspath(self.dest)
        # The directories from ``parent`` up to the first one already known. The walk
        # stops at the destination, or above it. Compared with ``dest_prefix``, not
        # ``dest``: under ``dest="."`` a member's path is ``s/x``, whose top
        # directory ``s`` is as long as ``.``, and the prefix is ``""``.
        prefix_len = len(self.dest_prefix)
        unknown: list[str] = []
        answer = False
        current = parent
        while True:
            known = cache.get(current)
            if known is not None:
                answer = known
                break
            if current == dest or len(current) < prefix_len or not current:
                break
            unknown.append(current)
            head = os.path.dirname(current)
            if head == current:
                break
            current = head
        # Down again: once one is under a run link, every directory below it is. Below
        # a name that is not a directory or link on disk, nothing is.
        for directory in reversed(unknown):
            if not answer:
                found = self._is_run_symlink(Path(directory))
                if found is None:
                    return False
                answer = found
            cache[directory] = answer
        return answer

    def _is_run_symlink(self, path: Path) -> bool | None:
        """Whether the entry at ``path`` is a symlink this run created, the same
        entry and not one put in its place since, or a symlink the caller had whose
        resolution goes through one: the caller's ``c -> s/sub`` after the run's
        ``s -> e`` (``LinkWatch.caller_link_reaches``). ``None`` when nothing, or a
        file, is at ``path``: a later member may put a link there without removing a
        directory or link, which is what clears the cache."""
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return None
        if not is_link(path, st):
            return False if stat.S_ISDIR(st.st_mode) else None
        if self.is_run_link_entry(path, st):
            return True
        return self._links.caller_link_reaches(
            path, lambda found, found_st: self.is_run_link_entry(Path(found), found_st)
        )

    def is_run_link_entry(self, path: Path, st: os.stat_result) -> bool:
        """Whether the symlink at ``path``, ``lstat``-ed as ``st``, is one this run
        created. Decided by identity, not by spelling, so a case variant, a name
        Windows trims or an 8.3 short name that reaches the link is caught too. Where
        the filesystem reports inode 0, by ``physical_key``, which folds case and
        trims a trailing dot or space.

        The run's link must still be where it was made. Once it was replaced or removed,
        another symlink can have its inode number: a dry run copies the caller's in as
        the members name them, and some filesystems (ext4) reuse a number at once."""
        if not st.st_ino:
            return self.physical_key(path) in self._run_symlink_keys
        identity = (st.st_dev, st.st_ino)
        made_at = self._run_symlinks.get(identity)
        if made_at is None:
            return False
        try:
            there = os.lstat(long_path(made_at))
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            # Cannot tell: refused, as for the run's link.
            return True
        return (there.st_dev, there.st_ino) == identity
