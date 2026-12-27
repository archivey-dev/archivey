"""The dry run's scratch tree: a private copy of the destination that a dry run extracts
into for real, and the translation of every path it reports back to the caller's dest.

The copy starts empty and is filled from dest as the pass goes (``DryRun.bring_in``):
each entry of dest that a member's path, link target or hardlink source names is copied
in before the pass looks at it, a file as an empty file and a link as a link.
dest itself is only read.

``ExtractionCoordinator`` is the only user. Its ``run`` enters :func:`scratch_for` and
extracts into the scratch directory with the ``DryRun`` set as ``_dry``. The pass's steps
call ``bring_in``, ``bring_in_link``, ``bring_in_candidate``, ``target_on_disk``,
``shown``, ``sink`` and ``check_creatable`` through it, and ``run`` reports through
:meth:`DryRun.rebase_result`, :meth:`DryRun.rebase_os_error` and :meth:`DryRun.record`.
``ExtractionCoordinator.run``'s docstring describes what a dry run shows and where it
says less than a real run would.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import tempfile
from collections.abc import Generator, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import BinaryIO, NamedTuple

from archivey.internal.dataclass_copy import copy_with
from archivey.internal.filters import (
    collision_key,
    folded_name,
    resolve_or_raise_on_loop,
    strip_absolute_root,
)
from archivey.internal.logs import extraction as logger
from archivey.internal.long_paths import long_path, plain, plain_os_error
from archivey.internal.windows_reparse import (
    create_junction,
    entry_is_junction,
    is_junction,
    is_link,
)
from archivey.types import ArchiveMember, ExtractionPolicy, ExtractionResult, MemberType

# Prefix of the private scratch directory a dry run extracts into. Removed when the run
# ends, like the temp files atomic writes stage.
DRY_RUN_PREFIX = "archivey-dry-run-"

# How many symlinks ``DryRun.bring_in`` follows on one path, the bound Linux puts on a
# resolution (``MAXSYMLINKS``): past it the path does not resolve, so nothing further
# on it is looked at.
_MAX_LINK_HOPS = 40

# ``DryRun._walk`` components: restart at the scratch root, and stop (the path has left
# the scratch tree). No entry on disk has either name, as a name cannot hold a NUL; a
# member name that holds one is refused by ``check_universal``, and before that it can
# only restart or stop the walk inside the scratch tree.
_FROM_ROOT = "\0root"
_OUTSIDE = "\0outside"


def _dir_copy_mode(mode: int) -> int:
    """The mode of the scratch copy of a directory of dest that has ``mode``: the same
    bits, setgid and sticky included, plus the owner's read, write and search bits, so
    the copy can be filled and walked."""
    return stat.S_IMODE(mode) | stat.S_IRWXU


def _fold(name: str) -> str:
    """``name`` as a case-insensitive, normalizing filesystem compares it."""
    return folded_name(name)


def _trim(name: str) -> str:
    """``name`` as Win32 also compares it, without a trailing dot or space: the
    collision map's key under ``STANDARD`` (``collision_key``). Looked up only when
    ``_fold`` finds nothing (``_bring``): where a filesystem folds case but
    does not trim, ``a.`` is another entry beside ``a``."""
    return collision_key(name, ExtractionPolicy.STANDARD)


def _with_ancestors(into: set[str], rel: str) -> None:
    """Add ``rel``, a ``/``-separated path, and each of its ancestors to ``into``.

    Nearest first, stopping at one already there, as its ancestors are too, so a deep
    tree costs one string per entry rather than one per entry and level."""
    while rel and rel not in into:
        into.add(rel)
        rel = rel.rpartition("/")[0]


def scratch_tree(
    root: Path,
) -> tuple[tuple[tuple[str, bool], ...], tuple[tuple[str, str], ...]] | None:
    """Every entry under ``root``, as (its path relative to ``root`` with ``/``
    separators, whether it is a directory and not a link), and every link (a symlink,
    or a Windows junction, which only the copy of one of dest's can be), as
    (that path, its target), each sorted; ``None`` when part of the tree could not be
    read.

    Directories are listed without following links. A directory that cannot be listed,
    or a link that cannot be read, makes the whole record ``None`` rather than leaving
    it out: the CLI's hoist keeps a tree it could not fully walk, and a partial record
    would let the prediction move it.
    """
    found = []
    links = []
    pending = [root]
    try:
        while pending:
            directory = pending.pop()
            # Listed in the long-path form, so a deep directory can be read; each
            # entry's path is named plain again to be placed under ``root``. A
            # directory short enough to be listed as given can hold an entry whose
            # path is not, so a link is read through the helper again.
            with os.scandir(long_path(directory)) as entries:
                for entry in entries:
                    path = Path(plain(entry.path))
                    rel = path.relative_to(root).as_posix()
                    linked = _is_link(entry)
                    is_dir = not linked and entry.is_dir(follow_symlinks=False)
                    found.append((rel, is_dir))
                    if linked:
                        links.append((rel, plain(os.readlink(long_path(entry.path)))))
                    elif is_dir:
                        pending.append(path)
    except OSError:
        return None
    return tuple(sorted(found)), tuple(sorted(links))


#: Whether ``remove_scratch`` can walk by directory descriptor (POSIX): it lists a
#: directory by its descriptor and removes, changes and opens entries relative to it.
_FD_WALK = (
    os.scandir in os.supports_fd
    and os.open in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.chmod in os.supports_dir_fd
)

_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def remove_scratch(root: Path) -> None:
    """Remove a private directory a run extracted into (a dry run's scratch directory,
    or the staging folder of ``OnProblem.DISCARD``), whatever modes the archive gave its
    entries.

    A stored mode can leave a directory unwritable (or unreadable), and a file read-only,
    which Windows refuses to unlink. Each real entry is opened up first; symlinks are
    removed, never followed. A failure is logged rather than raised: the run's own
    outcome is what the caller needs to see.

    The walk is a loop over an explicit stack, not ``os.fwalk``, ``os.walk`` or
    ``shutil.rmtree``: before Python 3.13 those recurse once per level, so a tree
    deeper than the interpreter's recursion limit (an archive of ``a/a/a/…/f``) would
    raise ``RecursionError``.
    """
    try:
        # In the long-path form throughout, so the walk can reach a deep entry.
        top = os.fspath(long_path(root))
        os.chmod(top, 0o700)
        if _FD_WALK:
            _remove_tree_by_descriptor(top)
        else:
            _remove_tree_by_path(top)
    except OSError as exc:
        plain_os_error(exc)
        logger.warning("Could not remove temporary directory %r: %s", str(root), exc)


def _remove_tree_by_descriptor(top: str) -> None:
    """Remove the directory ``top`` and everything in it, by directory descriptor.

    Relative to each directory's descriptor: links in the archive can build a tree
    whose full paths pass PATH_MAX, which no path-based call reaches. (``scratch_tree``
    keeps the path form; a tree it cannot list is reported as ``None``.) At most three
    descriptors are open, whatever the depth: the walk holds only the current
    directory's (plus the next one while it moves, and the copy ``os.scandir`` makes),
    goes back up through ``..``, and checks that it is the directory it came from.
    """
    fd = os.open(top, _DIR_FLAGS)
    try:
        # One frame per directory from ``top`` down to the current one: its name in
        # its parent (``None`` for ``top``), its identity, and the subdirectories in it
        # still to remove.
        frames: list[tuple[str | None, tuple[int, int], list[str]]] = [
            (None, _identity(os.fstat(fd)), _clear_files_at(fd))
        ]
        while frames:
            name, _, subdirs = frames[-1]
            if subdirs:
                child_name = subdirs.pop()
                os.chmod(child_name, 0o700, dir_fd=fd)
                child = os.open(child_name, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
                frames.append(
                    (child_name, _identity(os.fstat(fd)), _clear_files_at(fd))
                )
                continue
            frames.pop()
            if name is None:
                break
            parent = os.open("..", _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = parent
            if _identity(os.fstat(fd)) != frames[-1][1]:
                raise OSError(
                    errno.ESTALE, "Directory moved during removal", os.fsdecode(name)
                )
            os.rmdir(name, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(top)


def _identity(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


def _clear_files_at(fd: int) -> list[str]:
    """Remove every entry of the directory open as ``fd`` but its subdirectories, and
    return their names. A symlink is removed, never followed."""
    with os.scandir(fd) as entries:
        listed = [
            (entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries
        ]
    subdirs = []
    for name, is_dir in listed:
        if is_dir:
            subdirs.append(name)
        else:
            os.unlink(name, dir_fd=fd)
    return subdirs


def _remove_tree_by_path(top: str) -> None:
    """Remove the directory ``top`` and everything in it, by path (Windows).

    Each entry's path goes through ``long_path`` on its own: a directory short enough
    to be named as given can hold an entry whose path is past the limit."""
    frames = [(top, _clear_files(top))]
    while frames:
        path, subdirs = frames[-1]
        if subdirs:
            child = _entry_path(path, subdirs.pop())
            os.chmod(child, 0o700)
            frames.append((child, _clear_files(child)))
            continue
        frames.pop()
        os.rmdir(path)


def _clear_files(directory: str) -> list[str]:
    """Remove every entry of ``directory`` but its subdirectories, and return their
    names. A symlink or a junction is removed, never followed; a file is made
    writable first, as Windows will not unlink a read-only one."""
    with os.scandir(directory) as entries:
        listed = [
            (entry.name, entry.is_dir(follow_symlinks=False), _is_link(entry))
            for entry in entries
        ]
    subdirs = []
    for name, is_dir, linked in listed:
        path = _entry_path(directory, name)
        if linked:
            # ``rmdir`` removes a junction or a symlink to a directory, ``unlink`` a
            # symlink to anything else; neither touches what it points to.
            if is_dir:
                os.rmdir(path)
            else:
                os.unlink(path)
        elif is_dir:
            subdirs.append(name)
        else:
            os.chmod(path, 0o600)
            os.unlink(path)
    return subdirs


def _entry_path(directory: str, name: str) -> str:
    """The path of ``name`` in ``directory``, for a filesystem call."""
    return os.fspath(long_path(os.path.join(directory, name)))


def _is_link(entry: os.DirEntry[str]) -> bool:
    """Whether ``entry`` is a symlink or a Windows junction: an entry that a walk
    removes without entering."""
    return entry.is_symlink() or entry_is_junction(
        entry, entry.stat(follow_symlinks=False)
    )


class _Copy(NamedTuple):
    """An entry ``DryRun`` copied into the scratch tree from dest (``_copy_in``)."""

    # The entry of dest it copies.
    source: Path
    # The copy's inode when made, and whether it is a directory: a directory that
    # the pass removed and the run made again is not the copy (``DryRun._source_of``).
    ino: int
    is_dir: bool


class _Listing(NamedTuple):
    """The names in a directory of dest, read once (``DryRun._listing``)."""

    source: Path
    # Sorted, so the entry ``_bring_one`` copies is the same on every run.
    names: tuple[str, ...]
    present: frozenset[str]
    # Each name by its ``_fold`` key.
    folded: dict[str, str]
    # Each name by its ``_trim`` key: the last resort of ``_bring``, after the
    # exact, folded and exactly trimmed spellings. Sort order only breaks a tie
    # between names that no closer spelling told apart.
    trimmed: dict[str, str]


class ScratchRecord(NamedTuple):
    """What a dry run's pass left in the scratch copy of dest (``DryRun.record``)."""

    # The entries directly under it: (name, whether a directory and not a symlink).
    top_level: tuple[tuple[str, bool], ...] | None
    # Every entry of the tree and every symlink with its target, by ``/``-separated
    # path (``scratch_tree``); recorded only when ``top_level`` holds one entry.
    entries: tuple[tuple[str, bool], ...] | None
    links: tuple[tuple[str, str], ...] | None


@dataclass
class DryRun:
    """Where a dry run extracts, and how its paths are shown under the caller's dest.

    Built by ``scratch_for`` for the length of one dry run.
    """

    # The directory the pass extracts into, inside a private scratch directory, and
    # the destination the caller named, which every path the run reports is
    # translated back to (``shown``).
    scratch: Path
    shown_dest: Path
    # The destination exactly as the caller gave it, which a real run looks at and
    # creates; every path it reports is under ``shown_dest``
    # (``extraction._fixed_dest``).
    named_dest: Path
    # The scratch directory spelled as the pass is handed it, and where a path under
    # its ``os.path.abspath`` spelling is shown. A real run reports paths built from
    # ``dest`` as given, but an OSError about a staging file names it as ``tempfile``
    # spells it, through ``os.path.abspath``: absolute, ``..`` collapsed, symlinks
    # kept. Where those two spellings of dest differ, the pass is handed a spelling
    # of the scratch directory that differs from its own ``abspath`` the same way, so
    # each path can be shown in the spelling a real run would give it.
    # (``dest.resolve()`` spells one thing a real run reports, the path of a symlink
    # loop under dest (``rebase_os_error``). Else it is only for matching link
    # targets, ``dest_spellings``.)
    scratch_given: Path
    shown_abspath: Path
    # The caller's destination as the absolute path they gave and as it resolves,
    # which an absolute link target is matched against (``target_on_disk``).
    dest_spellings: tuple[PurePath, PurePath]
    # Where FILE bodies go instead of the file (``os.devnull``).
    sink: BinaryIO
    # What each scratch directory's counterpart in dest holds, once read; ``None``
    # for a directory that stands for none, or one that cannot be listed.
    _listings: dict[Path, _Listing | None] = field(default_factory=dict)
    # Each entry copied in from dest, by its scratch path (``_copy_in``).
    _copies: dict[Path, _Copy] = field(default_factory=dict)
    # The scratch paths whose counterpart in dest was looked for. Each is looked for
    # once, so an entry the pass removed is not copied in again.
    _considered: set[Path] = field(default_factory=set)

    # The walk components (``_walk``) of each link target ``target_on_disk`` gave,
    # by that target: read back from a link of the scratch tree, the target maps to
    # the parts it was made from, so the walk and the checks place it alike.
    _walks: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def target_on_disk(self, target: str) -> str:
        """The target a link is created with: an absolute target that names a path
        under dest is rewritten to the same path under the scratch copy.

        Matched by name against dest as given and as it resolves. A target that
        spells dest some other way (``x/../out``, or through a symlink outside dest)
        is matched by the shortest leading part of it that resolves to dest, on the
        real filesystem: that part is outside dest, where a real run resolves it the
        same way. A component that does not exist is kept as a name and taken off by
        a later ``..``, as resolving the path does, so ``/srv/gone/../out/x`` matches
        too. The OS cannot follow such a target past ``gone``, so its rewrite passes
        through a name that does not exist either, in the private directory that holds
        the scratch copy (dest and its parents do not count: a real run creates them).
        What follows dest in the target is not resolved, so ``..`` components and
        symlinks there are left for the checks that resolve the link. Any other target
        is returned as it is.

        A rewritten target is remembered with the path under dest it names, which
        ``_link_parts`` gives the walk for it, so the walk copies in what the checks
        then resolve through, whichever spelling the rewrite has.

        The cost is linear in the target's depth, which the archive chooses. The
        target's parts are compared with dest's no further than dest's length, the
        names past a component that does not exist are kept in a list and never
        joined, and only a step that exists is resolved, as the resolved path before
        it plus one name.
        """
        on_disk, rest = self._match(target)
        if rest is not None:
            self._walks[on_disk] = (_FROM_ROOT, *rest)
        return on_disk

    def _match(self, target: str) -> tuple[str, tuple[str, ...] | None]:
        """``target_on_disk``'s target, with the parts of the target that follow dest
        when it names a path under dest, else ``None``."""
        pure = PurePath(target)
        if not pure.anchor:
            return target, None
        if not pure.drive:
            # Windows root-relative (a target like \x): pathlib joins it onto the
            # link's own drive, which is dest's. A no-op elsewhere, where drive is "".
            pure = PurePath(self.dest_spellings[0].drive + target)
        parts = pure.parts
        fold = os.path.normcase  # as PurePath compares: case folded on Windows
        for spelling in self.dest_spellings:
            # ``is_relative_to``, without its walk over every parent of the target.
            leading = spelling.parts
            if len(parts) >= len(leading) and all(
                fold(mine) == fold(theirs)
                for mine, theirs in zip(parts, leading, strict=False)
            ):
                return self._rewrite(parts[len(leading) :], detoured=False)
        # The target's leading part so far, as ``Path.resolve`` spells it: ``base``,
        # resolved on the real filesystem, then ``extra``, the names past a component
        # of it that does not exist; a ``..`` takes the last of those off. Both are
        # compared folded against dest's parts, so dest's length bounds each compare.
        dest = tuple(fold(part) for part in self.dest_spellings[1].parts)
        base = parts[0]
        base_parts: tuple[str, ...] = (fold(base),)
        extra: list[str] = []
        # Whether a component that does not exist, and that a real run does not
        # create (dest and its parents), is on the way.
        detoured = False
        for end in range(2, len(parts) + 1):
            part = parts[end - 1]
            if extra:
                if part == "..":
                    extra.pop()
                else:
                    extra.append(fold(part))
            else:
                try:
                    step = os.path.join(base, part)
                    if os.path.lexists(long_path(step)):
                        base = plain(os.path.realpath(long_path(step)))
                        base_parts = tuple(fold(p) for p in PurePath(base).parts)
                    else:
                        extra.append(fold(part))
                except (OSError, ValueError):
                    return target, None
            depth = len(base_parts) + len(extra)
            # Whether the leading part is dest or one of its parents.
            above = (
                depth <= len(dest)
                and base_parts == dest[: len(base_parts)]
                and tuple(extra) == dest[len(base_parts) : depth]
            )
            if extra and part != ".." and not above:
                detoured = True
            if above and depth == len(dest):
                return self._rewrite(parts[end:], detoured=detoured)
        return target, None

    def _rewrite(
        self, rest: tuple[str, ...], *, detoured: bool
    ) -> tuple[str, tuple[str, ...]]:
        """The target naming ``rest`` under the scratch copy, and ``rest``.

        ``detoured``: the OS does not take a missing name off with a later ``..``; it
        stops there, and a link through it leads nowhere, while the checks, which
        resolve the path as ``Path.resolve`` does, find it inside dest. The target
        then keeps one missing name on the way, in the private directory that holds
        the scratch copy, so both still hold. That directory holds only the scratch
        copy and ``scratch_for``'s detour, named ``_`` or ``__``, so the gap's name
        exists there only if it is the scratch copy's own.
        """
        if not detoured:
            return str(self.scratch.joinpath(*rest)), rest
        gap = "missing" if self.scratch.name != "missing" else "missing_"
        return (
            str(self.scratch.parent.joinpath(gap, "..", self.scratch.name, *rest)),
            rest,
        )

    def shown(self, path: Path) -> Path:
        """``path`` as the caller sees it: a scratch path under their dest, spelled as
        a real run would spell it (see ``scratch_given``)."""
        for scratch, shown in (
            (self.scratch_given, self.shown_dest),
            (self.scratch, self.shown_abspath),
        ):
            try:
                return shown / path.relative_to(scratch)
            except ValueError:
                continue
        return path

    def rebase_result(self, result: ExtractionResult) -> ExtractionResult:
        """``result`` with each path in it, and the file names in an ``OSError`` it
        carries, shown under the caller's dest (``shown``)."""
        if isinstance(result.error, OSError):
            self.rebase_os_error(result.error)
        return copy_with(
            result,
            path=None if result.path is None else self.shown(result.path),
            requested_path=(
                None
                if result.requested_path is None
                else self.shown(result.requested_path)
            ),
            collided_with=(
                None
                if result.collided_with is None
                else self.shown(result.collided_with)
            ),
        )

    def rebase_os_error(self, exc: OSError, *, resolved: bool = False) -> None:
        """Point a filesystem error's file names at the caller's dest, without the
        long-path prefix, in place.

        With ``resolved``, the error names a path the pass built from the resolved
        scratch directory, where a real run names one built from the resolved dest
        (``check_universal``'s symlink loop): it is shown under the resolved dest."""
        for attr in ("filename", "filename2"):
            value = getattr(exc, attr, None)
            if isinstance(value, str):
                path = Path(plain(value))
                shown = self._shown_resolved(path) if resolved else None
                setattr(exc, attr, str(shown or self.shown(path)))

    def _shown_resolved(self, path: Path) -> Path | None:
        """``path``, under the resolved scratch directory, under the resolved dest;
        ``None`` for a path outside it."""
        try:
            rest = path.relative_to(self.scratch)
        except ValueError:
            return None
        return Path(self.dest_spellings[1]) / rest

    def record(self, made: Iterable[Path]) -> ScratchRecord:
        """What the pass left in the scratch copy of dest, for ``ExtractionReport``:
        the entries directly under it, and, when there is exactly one, every entry and
        symlink of the tree (``scratch_tree``), which the CLI's hoist prediction walks.
        ``None`` for what could not be read.

        Only what the run made counts, as only that is in a real run's results.
        ``made`` is the coordinator's own record of it: every path it wrote or
        created, and every path an extracted result names (a directory member that
        merged into one of the caller's directories). An entry copied in from dest
        counts only when it is one of those or holds one."""
        copied = {rel for path in self._copies if (rel := self._rel(path))}
        ours: set[str] = set()
        for path in made:
            rel = self._rel(path)
            if rel:
                _with_ancestors(ours, rel)
        top: tuple[tuple[str, bool], ...] | None = None
        with (
            contextlib.suppress(OSError),
            os.scandir(long_path(self.scratch)) as entries,
        ):
            top = tuple(
                sorted(
                    (
                        entry.name,
                        not _is_link(entry) and entry.is_dir(follow_symlinks=False),
                    )
                    for entry in entries
                    if entry.name not in copied or entry.name in ours
                )
            )
        if top is None or len(top) != 1:
            return ScratchRecord(top, None, None)
        tree = scratch_tree(self.scratch)
        if tree is None:
            return ScratchRecord(top, None, None)
        entries, links = tree
        if copied:
            entries = tuple(e for e in entries if e[0] not in copied or e[0] in ours)
            links = tuple(e for e in links if e[0] not in copied or e[0] in ours)
        return ScratchRecord(top, entries, links)

    def _rel(self, path: Path) -> str:
        """``path``, a path of the pass in either spelling of the scratch directory,
        relative to it with ``/`` separators; ``""`` for the scratch directory itself
        or a path outside it."""
        for base in (self.scratch_given, self.scratch):
            try:
                rel = path.relative_to(base).as_posix()
            except ValueError:
                continue
            return "" if rel == "." else rel
        return ""

    # --- what dest holds already ---------------------------------------------------

    def bring_in(self, member: ArchiveMember) -> None:
        """Copy into the scratch tree the entries of dest that handling ``member`` can
        look at, so the pass meets them where a real run meets them in dest.

        ``member`` is the member as it reaches disk. Copied are the entry of dest at
        each component of its path, followed through symlinks as the OS resolves the
        path; and, when the path names a directory, one entry of it, so the pass
        finds it not empty when it is not. The same is done along a symlink's target
        from the link's directory, and along a hardlink's source as the policy
        checks it, re-rooted. Each path is looked for once. The names a RENAME tries
        are copied in one at a time, as it tries them (``bring_in_candidate``).
        """
        # Read first for every member: it gives the scratch root dest's mode, which a
        # `./` member, whose path has no component, keeps.
        self._listing(self.scratch)
        rel = PurePath(member.name.rstrip("/"))
        if rel.anchor:
            return  # ``check_universal`` refuses it, so nothing is placed
        self._walk(rel.parts, leaf=True)
        target = member.link_target
        if target is None:
            return
        if member.type is MemberType.HARDLINK:
            # ``_source_refused`` checks the source re-rooted, as a policy writes it.
            # When the target is another link, the source it checks is the end of
            # the chain, which ``_policy_refuses`` brings in through
            # ``_check_universal`` as it checks it.
            self._walk(PurePath(strip_absolute_root(target.rstrip("/"))).parts)
        elif member.type is MemberType.SYMLINK:
            on_disk = self._link_parts(self.target_on_disk(target))
            self._walk((*rel.parent.parts, *on_disk))

    def bring_in_link(self, path: Path, target: str) -> None:
        """Copy into the scratch tree the entries of dest that the pass's symlink at
        ``path``, with the target ``target`` on disk, resolves through now.

        A later member can change a path that the link resolves through, and the
        recheck then resolves it again (``_recheck_links``). The new route can pass
        entries of dest that ``bring_in`` did not copy when the link was made."""
        rel = self._rel(path.parent)
        if not rel and path.parent not in (self.scratch, self.scratch_given):
            return  # outside the scratch tree: not a link of the pass
        self._walk((*PurePath(rel).parts, *self._link_parts(target)))

    def _link_parts(self, target: str) -> tuple[str, ...]:
        """The ``_walk`` components of a symlink of the scratch tree whose target is
        ``target``: from the link's directory, from the scratch root for an absolute
        target under it, and ``_OUTSIDE`` for any other absolute target. A target
        ``target_on_disk`` rewrote is placed by the parts it was made from, whatever
        its spelling (``_walks``)."""
        walk = self._walks.get(target)
        if walk is not None:
            return walk
        pure = PurePath(target)
        if not pure.anchor:
            return pure.parts
        try:
            return (_FROM_ROOT, *pure.relative_to(self.scratch).parts)
        except ValueError:
            return (_OUTSIDE,)

    def _walk(self, parts: tuple[str, ...], *, leaf: bool = False) -> None:
        """Follow ``parts`` from the scratch root as the OS resolves a path, copying in
        the entry of dest at each component first (``_bring``). It stops where the
        path leaves the scratch tree, or ends past a file or nothing. A file or a
        missing name on the way is kept as a name and taken off by a later ``..``, as
        the checks resolve the path (``Path.resolve``, and ``_match``'s ``extra``), so
        the walk goes on from there. A restart at the scratch root (an absolute link
        target, after a link member's own directory) drops the kept names, as an
        absolute path does. Above the scratch root it can only come back in by dest's
        name (``../out/x``), as the scratch root is the one entry there named like
        dest (``scratch_for``).

        With ``leaf``, ``parts`` is a member's own path: when it ends on a directory,
        one entry of it is copied in (``_bring_one``). A symlink on the way there is
        followed as the pass follows it; one at the last component ends the probe,
        as the pass meets the link itself there."""
        pending = list(reversed(parts))
        current = self.scratch
        above = self.scratch.parent
        ends_on_directory = False
        hops = 0
        # The names kept past a file or a missing name, not yet taken off by "..".
        kept = 0
        while pending:
            part = pending.pop()
            ends_on_directory = False
            if part == _FROM_ROOT:
                current = self.scratch
                kept = 0
                continue
            if part == _OUTSIDE:
                return
            if kept:
                kept += -1 if part == ".." else 1
                continue
            if current == above and part != self.scratch.name:
                return
            if part == "..":
                current = current.parent
                continue
            if current != above:
                self._bring(current, part)
            path = current / part
            try:
                st = os.lstat(long_path(path))
            except (OSError, ValueError):  # missing, or a name the OS does not take
                kept = 1
                continue
            linked = is_link(path, st)
            if stat.S_ISDIR(st.st_mode) and not linked:
                current = path
                ends_on_directory = True
                continue
            if not linked:
                kept = 1
                continue
            hops += 1
            if not pending:
                # The path's last component is a symlink: the pass meets the link
                # there, never a directory to find empty. A symlink on the way to
                # the last component leaves the probe on (``a -> sub``, ``a/b``).
                leaf = False
            if hops > _MAX_LINK_HOPS:
                return
            try:
                target = plain(os.readlink(long_path(path)))
            except OSError:
                return
            pending.extend(reversed(self._link_parts(target)))
        if leaf and ends_on_directory:
            self._bring_one(current)

    def bring_in_candidate(self, path: Path) -> None:
        """Copy in the entry of dest that ``path`` stands for, a name a RENAME is
        about to try (``ExtractionCoordinator._derive_free_name``): the probe then
        meets what a real run's probe meets in dest. The exact name, so no guess at
        how a held name was numbered can miss one. Walked from the scratch root, as
        ``bring_in`` walks a member's path: the candidate's directory can be reached
        through a symlink of the caller's."""
        rel = self._rel(path)
        if rel:
            self._walk(PurePath(rel).parts)

    def _bring(self, directory: Path, name: str) -> None:
        """Copy in the entry of dest that ``directory / name`` stands for, once.

        Looked for as the caller's filesystem looks: a name that dest finds under
        another case or normalization is copied under the name dest holds it by."""
        path = directory / name
        if path in self._considered:
            return
        self._considered.add(path)
        listing = self._listing(directory)
        if listing is None:
            return
        # Most exact first: the name itself, then as the filesystem folds case, then
        # trimmed as Win32 trims it, and only last trimmed and folded too.
        stripped = name.rstrip(". ") or name
        held = (
            name
            if name in listing.present
            else listing.folded.get(_fold(name))
            or (stripped if stripped in listing.present else None)
            or listing.trimmed.get(_trim(name))
        )
        if held is not None and (
            held == name or os.path.lexists(long_path(listing.source / name))
        ):
            self._copy_named(directory, listing, held)

    def _bring_one(self, directory: Path) -> None:
        """Copy in one entry of the directory of dest that ``directory`` stands for,
        when the scratch copy holds none: REPLACE removes a directory only when it is
        empty, and one entry is enough to show it is not."""
        listing = self._listing(directory)
        if listing is None or not listing.names:
            return
        try:
            with os.scandir(long_path(directory)) as entries:
                if next(entries, None) is not None:
                    return
        except OSError:
            return
        for name in listing.names:
            if directory / name not in self._considered:
                self._copy_named(directory, listing, name)
                return

    def _copy_named(self, directory: Path, listing: _Listing, name: str) -> None:
        """Copy ``listing``'s entry ``name`` to ``directory / name``, unless that path
        was looked for already or is taken."""
        path = directory / name
        if path in self._copies:
            return
        self._considered.add(path)
        if not os.path.lexists(long_path(path)):
            self._copy_in(listing.source / name, path)

    def _listing(self, directory: Path) -> _Listing | None:
        """The names in the directory of dest that ``directory`` stands for
        (``_source_of``), read once."""
        if directory in self._listings:
            return self._listings[directory]
        listing = None
        source = self._source_of(directory)
        if source is not None:
            try:
                names = sorted(os.listdir(long_path(source)))
            except OSError as exc:
                # The pass then meets none of what it holds.
                plain_os_error(exc)
                logger.debug("Dry run could not list %r: %s", str(source), exc)
            else:
                trimmed: dict[str, str] = {}
                for name in names:
                    trimmed.setdefault(_trim(name), name)
                listing = _Listing(
                    source,
                    tuple(names),
                    frozenset(names),
                    {_fold(name): name for name in names},
                    trimmed,
                )
        self._listings[directory] = listing
        return listing

    def _source_of(self, directory: Path) -> Path | None:
        """The directory of dest that the scratch directory ``directory`` stands for:
        dest for the scratch root, and for a directory copied in from dest the one it
        copies, while the pass has left it in place. A directory the run made stands
        for none."""
        if directory == self.scratch:
            try:
                st = os.stat(long_path(self.shown_dest))
            except (OSError, ValueError):
                return None
            if not stat.S_ISDIR(st.st_mode):
                return None
            # A `./` member keeps dest's mode, and reports it when it differs from
            # the member's own; the scratch root is given that mode.
            try:
                os.chmod(long_path(directory), _dir_copy_mode(st.st_mode))
            except OSError as exc:
                plain_os_error(exc)
                logger.debug("Dry run could not set the root's mode: %s", exc)
            return self.shown_dest
        copy = self._copies.get(directory)
        if copy is None or not copy.is_dir:
            return None
        try:
            st = os.lstat(long_path(directory))
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode) or st.st_ino != copy.ino:
            return None
        return copy.source

    def _copy_in(self, source: Path, path: Path) -> None:
        """Create at ``path`` a copy of ``source``, an entry of dest: a directory, with
        its entries left for later; an empty file with the file's mode; or a link with
        its target (``_copy_link``), rewritten as ``target_on_disk`` rewrites a link
        member's.

        A directory's copy gets the owner's read, write and search bits added to its
        mode (``_dir_copy_mode``). Anything that is not a directory or a symlink (a
        FIFO, a device) is copied as an empty file, as the pass treats each such entry
        as a file. So is a link the OS will not create (a symlink on Windows without
        the privilege). An entry that cannot be copied at all (it went away, the scratch
        filesystem is full, its name is too long there) is left out, so the pass
        meets nothing there, as it does in a directory that cannot be listed."""
        try:
            st = os.lstat(long_path(source))
            linked = is_link(source, st)
            if linked:
                if not self._copy_link(source, st, path):
                    open(long_path(path), "xb").close()
            elif stat.S_ISDIR(st.st_mode):
                os.mkdir(long_path(path))
                os.chmod(long_path(path), _dir_copy_mode(st.st_mode))
            else:
                open(long_path(path), "xb").close()
                os.chmod(long_path(path), stat.S_IMODE(st.st_mode))
            made = os.lstat(long_path(path))
        except OSError as exc:
            plain_os_error(exc)
            logger.debug("Dry run could not copy %r: %s", str(source), exc)
            with contextlib.suppress(OSError):
                if os.path.isdir(long_path(path)) and not os.path.islink(
                    long_path(path)
                ):
                    os.rmdir(long_path(path))
                elif os.path.lexists(long_path(path)):
                    os.unlink(long_path(path))
            return
        # ``lstat`` calls the copy of a junction a directory too.
        is_dir = not linked and stat.S_ISDIR(made.st_mode)
        self._copies[path] = _Copy(source, made.st_ino, is_dir)

    def _copy_link(self, source: Path, st: os.stat_result, path: Path) -> bool:
        """Create at ``path`` a link with the target of ``source`` (``st`` its
        ``lstat``); whether it was made. A junction is copied as a junction, which
        needs no privilege, and as a symlink where the scratch filesystem refuses
        one, or its target is not a path on a drive (``junction_reparse_data``)."""
        try:
            target = self.target_on_disk(plain(os.readlink(long_path(source))))
            if is_junction(st):
                try:
                    create_junction(path, target)
                except OSError as exc:
                    plain_os_error(exc)
                    logger.debug("Dry run could not make a junction: %s", exc)
                else:
                    return True
            os.symlink(
                target,
                long_path(path),
                target_is_directory=os.path.isdir(long_path(source)),
            )
        except OSError as exc:
            plain_os_error(exc)
            logger.debug("Dry run copies link %r as a file: %s", str(source), exc)
            return False
        return True

    def check_creatable(self) -> None:
        """Raise what ``mkdir(parents=True)`` would raise for the absent ``named_dest``,
        without creating it.

        The pass itself writes into the scratch directory, which exists already. Here
        the nearest part of dest that exists gets the questions ``mkdir`` would answer:
        that it can be resolved, is a directory, and can be written to. Each raises
        the error ``mkdir`` raises, naming the path it names. Whether it can be written
        to is asked with ``os.access``, which is a prediction, not the write: it checks
        the real user and group ids where ``mkdir`` uses the effective ones, the
        directory can change after it is asked, and on Windows it is not asked.
        """
        dest = self.named_dest
        child, ancestor = dest, dest.parent
        while not os.path.lexists(long_path(ancestor)) and ancestor != ancestor.parent:
            child, ancestor = ancestor, ancestor.parent
        try:
            st = os.stat(long_path(ancestor))
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                # A dangling symlink: mkdir meets it as an existing entry.
                raise FileExistsError(
                    errno.EEXIST, os.strerror(errno.EEXIST), str(ancestor)
                ) from None
            # ELOOP and the like, met while resolving dest itself.
            raise OSError(exc.errno, exc.strerror, str(dest)) from None
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(
                errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(dest)
            )
        if os.name == "nt":
            # os.access there reads the read-only attribute, which does not stop
            # creating entries in a directory.
            return
        if not os.access(long_path(ancestor), os.X_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(dest))
        if not os.access(long_path(ancestor), os.W_OK):
            # The first directory mkdir creates is the one it is refused.
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(child))


@contextlib.contextmanager
def scratch_for(dest: Path, named: Path | None = None) -> Generator[DryRun, None, None]:
    """A ``DryRun`` for ``dest``, its scratch copy created, and removed with everything
    under it when the block ends. ``named`` is the destination as the caller gave it,
    where ``dest`` is another spelling of it.

    The scratch copy is a directory named like dest, one level down in a private
    directory, so a relative link target that climbs out of dest by name
    (``../out/x``) comes back in. The private directory's path is resolved, so the
    pass's paths translate the same way whether they are built from the resolved dest
    (``ExtractionCoordinator._run``'s ``dest_root``) or from ``dest`` as given
    (macOS's /var -> /private/var).
    """
    given = Path(os.path.abspath(dest))
    try:
        resolved = resolve_or_raise_on_loop(given)
    except OSError:
        resolved = given
    scratch = Path(tempfile.mkdtemp(prefix=DRY_RUN_PREFIX)).resolve()
    work = scratch / (resolved.name or "dest")
    work_given = work
    detour: Path | None = None
    if str(dest) != str(given):
        if not dest.is_absolute():
            with contextlib.suppress(ValueError):  # Windows: on another drive
                work_given = Path(os.path.relpath(work))
        else:
            # Spelled with ``..``: so is the scratch directory, through a sibling.
            # Never named ``missing``, the name ``DryRun._rewrite`` needs absent here.
            detour = scratch / ("_" if work.name != "_" else "__")
            work_given = detour / ".." / work.name
    try:
        with open(os.devnull, "wb") as sink:
            dry = DryRun(
                scratch=work,
                shown_dest=dest,
                named_dest=dest if named is None else named,
                scratch_given=work_given,
                shown_abspath=given if work_given != work else dest,
                dest_spellings=(given, resolved),
                sink=sink,
            )
            try:
                os.mkdir(long_path(work))
                if detour is not None:
                    os.mkdir(long_path(detour))
            except OSError as exc:
                dry.rebase_os_error(exc)
                raise
            yield dry
    finally:
        remove_scratch(scratch)
