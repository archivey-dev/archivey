"""The step after ``extract`` wrote into a wrapper folder: lift a sole root out of it.

:func:`maybe_hoist_single_root` moves a single top-level entry from the wrapper to the
wrapper's parent, following the overwrite policy where something is there already.
:func:`predict_hoist` says what that move would do, for ``--dry-run``. Both return a
:class:`HoistResult`, whose :class:`Moves` lets the report name each entry where it
ended up.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from typing import TextIO

from archivey import ExtractionReport
from archivey.cli.format import escape_path, format_error_detail
from archivey.cli.smart_dest import free_name
from archivey.types import (
    OverwritePolicy,
)


@dataclass
class HoistResult:
    """Outcome of :func:`maybe_hoist_single_root` for reporting and exit code."""

    # Where the content is: the wrapper when not hoisted, and what is left of it when
    # the hoist stopped part-way.
    target: Path
    # Terminal-safe summary destination when the hoist decided it; ``None`` leaves it
    # to :func:`archivey.cli.extract_report._summary_dest_label`.
    dest_label: str | None = None
    ok: bool = True  # False → collision/failure; caller exits nonzero
    error: OSError | None = None  # Why the hoist failed; set when ``ok`` is False.
    renamed: int = 0
    # What the move did to each entry, so the report can name each member where it is
    # now; ``None`` when nothing moved.
    moves: Moves | None = None


@dataclass(frozen=True)
class Moves:
    """Where the hoist put each entry it moved out of the wrapper.

    ``names`` maps an entry's name in the wrapper (``/``-separated) to its name in the
    wrapper's parent after the move. A name that is not a key moved with its nearest
    ancestor that is. ``left_in`` names where the remainder is when the hoist stopped
    part-way: the wrapper, or the aside directory when the wrapper's name could not
    be taken back. A name under no key is still in that directory.
    """

    names: dict[str, str]
    left_in: str | None = None

    def place(self, relative: str) -> str:
        """``relative``'s name after the move."""
        parts = relative.split("/")
        for end in range(len(parts), 0, -1):
            moved = self.names.get("/".join(parts[:end]))
            if moved is not None:
                return "/".join([moved, *parts[end:]])
        if self.left_in is not None:
            return f"{self.left_in}/{relative}"
        return relative

    @classmethod
    def of(
        cls,
        moved: dict[str, Path],
        left_in: Path,
        *,
        stopped: bool = False,
    ) -> Moves:
        """What the hoist recorded in ``moved``, named from ``left_in``'s parent.

        ``left_in`` is the directory that holds whatever did not move: the wrapper,
        or the aside directory when the wrapper's name could not be taken back. Both
        share one parent. ``stopped`` when the merge did not finish.
        """
        return cls(
            {
                name: path.relative_to(left_in.parent).as_posix()
                for name, path in moved.items()
            },
            left_in.name if stopped else None,
        )


def is_real_dir(path: Path) -> bool:
    """Whether ``path`` is a directory itself, not a symlink to one."""
    return path.is_dir() and not path.is_symlink()


def _step_back(side: Path, wrapper: Path) -> Path:
    """Rename ``side`` back to ``wrapper``; return where the remainder now is.

    Only while ``wrapper`` is free: under ``--overwrite rename`` the merge can give a
    member that name, and a rename onto an empty directory would replace it. When
    the rename does not happen, the remainder stays in ``side``, which is returned.
    """
    if os.path.lexists(wrapper):
        return side
    try:
        side.rename(wrapper)
    except OSError:
        return side
    return wrapper


class _HoistConflict(Exception):
    """A collision the hoist does not resolve. Only ``rename`` settles a collision."""

    def __init__(self, dest: Path) -> None:
        super().__init__(str(dest))
        self.dest = dest


def _same_entry(a: Path, b: Path) -> bool:
    """Whether ``a`` and ``b`` name the same entry on disk, which the spelling cannot
    tell on a case-insensitive filesystem (``FILE`` and ``file``). False when either
    cannot be stat'ed, as when nothing is at it."""
    try:
        return os.path.samestat(os.lstat(a), os.lstat(b))
    except OSError:
        return False


def _off_dest(side: Path, wrapper: Path, dest: Path) -> Path:
    """Rename the aside directory ``side`` to the next ``<wrapper> (N)`` when it is the
    entry at ``dest``; return where it is.

    The root's stored name can be the aside name (``foo.tar`` holding ``foo (1)/``),
    and on a case-insensitive filesystem a different spelling (``FOO (1)/``) is the
    same entry too, so the filesystem decides, not the string. The next name was free
    while ``side`` held ``dest``, so it is never ``dest``.
    """
    if not _same_entry(side, dest):
        return side
    free = free_name(wrapper, is_dir=True)
    side.rename(free)
    return free


def _open_up(path: Path) -> int | None:
    """Give the directory at ``path`` owner read, write and search permission for a
    move; return the mode to put back, or ``None`` when nothing was changed (it is
    not a directory, or already has them).

    Extraction applies a directory's stored mode when the run ends, so a hoisted
    directory can be ``0o555``. Moving entries out of it needs write permission on
    it, and so does moving it to another parent, because its ``..`` entry changes.
    Without this, a non-root user's hoist failed where tar would have extracted.
    """
    st = os.lstat(path)
    mode = stat.S_IMODE(st.st_mode)
    if not stat.S_ISDIR(st.st_mode) or mode & stat.S_IRWXU == stat.S_IRWXU:
        return None
    os.chmod(path, mode | stat.S_IRWXU)
    return mode


def _put_back(path: Path, mode: int | None) -> None:
    """Restore the mode :func:`_open_up` changed, at the directory's current path."""
    if mode is not None:
        with contextlib.suppress(OSError):
            os.chmod(path, mode)


def _rename(src: Path, dest: Path) -> None:
    """``os.rename``, for a directory too that lacks owner write (:func:`_open_up`).
    The directory keeps its mode."""
    mode = _open_up(src)
    try:
        src.rename(dest)
    except BaseException:
        _put_back(src, mode)
        raise
    _put_back(dest, mode)


def _merge_move(
    src: Path,
    dest: Path,
    overwrite: OverwritePolicy,
    result: HoistResult,
    err: TextIO,
    name: str,
    moved: dict[str, Path],
) -> Path:
    """Move ``src`` to ``dest``, merging directories into existing directories. A
    file or symlink collision is resolved only under RENAME, which moves ours to a
    free name, as extracting directly into ``dest``'s parent does. The hoist neither
    replaces the operator's entry nor throws away ours, so every other policy
    resolves nothing (:func:`_policy_resolves`). Symlinks are moved as links and
    never descended into (on either side). A collision the policy cannot resolve
    raises :class:`_HoistConflict`; the caller checks the whole merge with
    :func:`_first_clash` before calling this, so that happens only when the cwd
    changed in between.

    ``name`` is ``src``'s name in the wrapper. Each entry moved or merged is recorded
    in ``moved`` under its name in the wrapper, with the path it took. A merged
    directory is recorded once all of it has moved, so a name under one the merge
    stopped in is still in the wrapper.

    Returns where ``src`` landed: ``dest``, or the free name a rename chose."""
    if not os.path.lexists(dest):
        _rename(src, dest)
        moved[name] = dest
        return dest
    src_is_dir = is_real_dir(src)
    dest_is_dir = is_real_dir(dest)
    if src_is_dir and dest_is_dir:
        # ``dest`` keeps its own mode, as a directory that was already there does
        # when extracting into it, and the line is the one extraction prints then.
        # ``src`` holds the archive's mode as extraction applied it, which is the
        # mode the library compares for ``-d .``: the member's, as the platform
        # stores it (on Windows only the read-only attribute, ``0o777`` or
        # ``0o555``; see ``_dir_mode_as_stored``).
        kept = stat.S_IMODE(os.stat(dest).st_mode)
        if kept != stat.S_IMODE(os.lstat(src).st_mode):
            print(
                f"kept existing directory's mode {kept:04o}: {escape_path(dest)}",
                file=err,
            )
        # ``src`` is opened up only to empty it.
        mode = _open_up(src)
        try:
            for entry in sorted(src.iterdir()):
                _merge_move(
                    entry,
                    dest / entry.name,
                    overwrite,
                    result,
                    err,
                    f"{name}/{entry.name}",
                    moved,
                )
            moved[name] = dest
            src.rmdir()
        except BaseException:
            _put_back(src, mode)
            raise
        return dest
    if not _policy_resolves(overwrite):
        # The hoist checked the whole merge first (:func:`_first_clash`), so this is
        # reached only when the cwd changed after that check. Stop; the caller keeps
        # the remainder under the wrapper and exits nonzero.
        raise _HoistConflict(dest)
    free = free_name(dest, is_dir=src_is_dir)
    _rename(src, free)
    moved[name] = free
    result.renamed += 1
    print(
        f"renamed: {escape_path(dest)} -> {escape_path(free)}",
        file=err,
    )
    return free


def _predict_merge(
    name: str,
    is_dir: bool,
    dest: Path,
    listing: Callable[[str], list[tuple[str, bool]]],
    moved: dict[str, Path],
    landed: dict[Path, bool],
) -> int:
    """Record in ``moved`` where :func:`_merge_move` would put the entry ``name``, and
    return how many entries it would rename. For a merge that :func:`_first_clash`
    let through, so every collision is one ``rename`` resolves.

    The same walk, in the same order, with nothing moved. ``landed`` stands for what
    the disk would hold by then: each path an earlier entry took, and whether it is a
    directory. It goes by spelling, so on a case-insensitive filesystem another
    spelling of such a path counts as free."""
    if dest in landed or os.path.lexists(dest):
        if is_dir and landed.get(dest, is_real_dir(dest)):
            moved[name] = dest
            return sum(
                _predict_merge(
                    f"{name}/{entry}",
                    entry_is_dir,
                    dest / entry,
                    listing,
                    moved,
                    landed,
                )
                for entry, entry_is_dir in listing(name)
            )
        dest = free_name(dest, is_dir=is_dir, taken=landed)
        renamed = 1
    else:
        renamed = 0
    # The entry moves whole, so everything under it lands with it.
    moved[name] = dest
    pending = [(name, is_dir, dest)]
    while pending:
        inside, inside_is_dir, path = pending.pop()
        landed[path] = inside_is_dir
        if inside_is_dir:
            pending.extend(
                (f"{inside}/{entry}", entry_is_dir, path / entry)
                for entry, entry_is_dir in listing(inside)
            )
    return renamed


def _policy_resolves(overwrite: OverwritePolicy) -> bool:
    """Whether :func:`_merge_move` resolves a collision: only ``rename`` does, by
    moving ours to a free name. ``replace`` and ``skip`` would replace the operator's
    entry or throw ours away, and the hoist, which the operator did not ask for, does
    neither: the content stays in the wrapper instead. Two directories merge, so they
    are no collision and are not asked about here."""
    return overwrite is OverwritePolicy.RENAME


def _first_clash(
    relative: str,
    src_is_dir: bool,
    dest: Path,
    overwrite: OverwritePolicy,
    listing: Callable[[str], list[tuple[str, bool]]],
) -> Path | None:
    """The first path where merging the entry at ``relative`` into ``dest`` would meet
    a collision ``overwrite`` cannot resolve (:func:`_policy_resolves`), or ``None``.

    The same walk as :func:`_merge_move`, without moving anything: directories merge,
    so only their contents can clash. ``listing`` gives the entries of the directory
    at a ``/``-separated path in the wrapper, as (name, is a directory and not a
    symlink), sorted as the merge visits them."""
    if not os.path.lexists(dest):
        return None
    dest_is_dir = is_real_dir(dest)
    if src_is_dir and dest_is_dir:
        for name, is_dir in listing(relative):
            clash = _first_clash(
                f"{relative}/{name}", is_dir, dest / name, overwrite, listing
            )
            if clash is not None:
                return clash
        return None
    # So under ``rename`` this walk never finds a clash. It still runs: listing the
    # tree first makes an unlistable directory fail the hoist with nothing moved,
    # rather than part-way through the merge.
    if _policy_resolves(overwrite):
        return None
    return dest


def _disk_listing(wrapper: Path) -> Callable[[str], list[tuple[str, bool]]]:
    """:func:`_first_clash`'s ``listing`` for the tree extracted into ``wrapper``.

    A directory extracted without owner read or search permission is opened up to be
    listed and then given its mode back, as the merge opens it up to empty it."""

    def listing(relative: str) -> list[tuple[str, bool]]:
        path = wrapper / relative
        mode = _open_up(path)
        try:
            return [
                (entry.name, is_real_dir(entry)) for entry in sorted(path.iterdir())
            ]
        finally:
            _put_back(path, mode)

    return listing


def _recorded_listing(
    entries: tuple[tuple[str, bool], ...],
) -> Callable[[str], list[tuple[str, bool]]]:
    """:func:`_first_clash`'s ``listing`` for a dry run, from the entries its scratch
    tree held (``ExtractionReport._dry_run_entries``)."""
    children: dict[str, list[tuple[str, bool]]] = {}
    for path, is_dir in entries:
        parent, _, name = path.rpartition("/")
        children.setdefault(parent, []).append((name, is_dir))
    for listed in children.values():
        listed.sort()
    return lambda relative: children.get(relative, [])


_MAX_LINK_HOPS = 40  # the Linux ``MAXSYMLINKS``


def _is_absolute_target(target: str) -> bool:
    """Whether a symlink target may be absolute, on either separator (a drive letter
    counts). Loose on purpose: inside :func:`_walk_stays_inside` a false match only
    blocks the hoist."""
    return target[:1] in ("/", "\\") or target[1:2] == ":"


# The separators the operating system reads in a symlink target. On POSIX ``\`` is
# an ordinary name character: ``a\b/..`` climbs one level, not none.
_LINK_SEPARATORS = ("/", "\\") if os.sep == "\\" else ("/",)


def _names_the_same_path_anywhere(target: str) -> bool:
    """Whether the symlink target names one path wherever the link is: absolute on
    this system, so moving the link does not change what it names. On POSIX only a
    leading ``/``; ``\\a`` is a relative name there."""
    if os.sep == "\\":
        # Rooted or drive-absolute; a drive-relative ``C:x`` is not absolute.
        return target[:1] in ("/", "\\") or (
            target[1:2] == ":" and target[2:3] in ("/", "\\")
        )
    return target.startswith("/")


def _readlink_on_disk(path: PurePath) -> str | None:
    """``path``'s target when it is a symlink on disk, else ``None``."""
    return os.readlink(path) if Path(path).is_symlink() else None


def _walk_stays_inside(
    start: PurePath,
    target: str,
    root: PurePath,
    hops: list[int],
    readlink: Callable[[PurePath], str | None] = _readlink_on_disk,
) -> PurePath | None:
    """Follow ``target`` from the directory ``start`` one component at a time, through
    any symlink on the way, and return where it ends; ``None`` when a step leaves
    ``root`` or reaches ``root``'s parent. ``hops`` is the symlink budget left, shared
    by the nested walks. ``readlink`` says whether a path is a symlink and where it
    points: the disk by default, a dry run's record of its scratch tree otherwise."""
    if _is_absolute_target(target):
        return None
    current = start
    if "\\" in _LINK_SEPARATORS:
        target = target.replace("\\", "/")
    for part in target.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if current == root:
                return None
            current = current.parent
            continue
        step = current / part
        try:
            inner = readlink(step)
        except OSError:
            return None
        if inner is not None:
            hops[0] -= 1
            if hops[0] < 0:
                return None
            landed = _walk_stays_inside(current, inner, root, hops, readlink)
            if landed is None:
                return None
            current = landed
        else:
            current = step
    return current


def _disk_links(root: Path) -> Iterator[tuple[PurePath, str]]:
    """Each symlink under ``root`` with its target, listed from disk as it is read."""
    pending = [root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink():
                    yield Path(entry.path), os.readlink(entry.path)
                elif entry.is_dir():
                    pending.append(Path(entry.path))


def _links_stay_inside(
    root: PurePath,
    links: Iterable[tuple[PurePath, str]],
    readlink: Callable[[PurePath], str | None] = _readlink_on_disk,
) -> bool:
    """Whether every symlink under ``root`` reaches its target without leaving ``root``.

    The hoist moves ``root`` one level up after extraction checked its links against
    the wrapper. A link whose path stays inside ``root`` at every step means the same
    thing after the move, because the whole tree moves together. A step above ``root``
    is where the move changes the meaning: ``wrapper/top/k ->
    ../../.ssh/authorized_keys`` stays inside the wrapper when the archive is named
    ``.ssh.tar``, and names the operator's own ``.ssh`` once ``top`` is moved up. Even
    one step up into the wrapper and back down can land on a name the working directory
    has and the wrapper did not, so that blocks too.

    The walk follows each symlink on the way, so a chain cannot hide a climb. A link
    whose own target is absolute (``usr/bin/pwsh -> /opt/...``, which only
    ``TRUSTED`` writes) names the same path after the move, so it does not block; an
    absolute target met on the way through another link's target does, since that
    walk leaves ``root``. A path that ends at nothing is walked by name. A directory
    that cannot be listed blocks too: what is under it was not checked.

    ``links`` is every symlink under ``root`` with its target, and ``readlink`` answers
    each step from the same source. An ``OSError`` raised while ``links`` is listed
    blocks: so a disk listing must be passed unconsumed, not as a list built first.
    """
    try:
        return all(
            _names_the_same_path_anywhere(target)
            or _walk_stays_inside(path.parent, target, root, [_MAX_LINK_HOPS], readlink)
            is not None
            for path, target in links
        )
    except OSError:
        # A directory the walk cannot list could hold anything: keep the tree
        # where it is rather than move what was not looked at.
        return False


def _disk_links_stay_inside(root: Path) -> bool:
    """:func:`_links_stay_inside` for a tree on disk, listed and read as it is walked."""
    return _links_stay_inside(root, _disk_links(root))


def _recorded_links_stay_inside(top: str, links: tuple[tuple[str, str], ...]) -> bool:
    """:func:`_links_stay_inside` for a dry run, over the symlinks its scratch tree
    held (``ExtractionReport._dry_run_links``) rather than a tree on disk: the same
    walk, with a path a symlink exactly when the record lists it."""
    targets: dict[PurePath, str] = {
        PurePosixPath(name): target for name, target in links
    }
    root = PurePosixPath(top)
    under = ((path, t) for path, t in targets.items() if root in path.parents)
    return _links_stay_inside(root, under, targets.get)


def _keep_reason(is_symlink: bool, links_leave: Callable[[], bool]) -> str | None:
    """Why the hoist leaves the wrapper's single entry in place, or ``None`` to move it.

    ``links_leave`` says whether a symlink in the entry may leave it on the way to its
    target, which includes a tree that could not be fully walked
    (:func:`_links_stay_inside`); it runs only when nothing earlier settled it.
    """
    if is_symlink:
        # A link's relative target is read from its own directory, which the move
        # changes from the wrapper to the working directory: `b -> passwd` would then
        # name the operator's own `passwd`, and `b -> ../etc/passwd` one outside it.
        return "its only entry is a symlink, which the move would repoint"
    if links_leave():
        return (
            "it may hold a symlink that points outside it, which a move would repoint"
        )
    return None


def _merge_with_links_reason(dest: Path) -> str:
    """Why the hoist keeps a tree with a symlink rather than merge it into ``dest``
    (:func:`_holds_a_symlink`)."""
    return (
        f"it holds a symlink, and merging it into the existing {escape_path(dest)}/ "
        "could make the link point through entries the archive did not make"
    )


def _is_merge(child: Path, dest: Path) -> bool:
    """Whether the hoist would merge the directory ``child`` into the existing
    directory ``dest``, rather than move it to a name nothing has."""
    return is_real_dir(child) and is_real_dir(dest)


def _holds_a_symlink(root: Path) -> bool:
    """Whether the tree under ``root`` holds a symlink; ``True`` when part of it
    cannot be listed, since what is there was not looked at.

    A merge keeps such a tree in the wrapper. Extraction and :func:`_links_stay_inside`
    judged each link against the wrapper, where a name the link goes through may not
    exist and is read by name. Once merged, the same name can be the operator's own
    entry: ``top/l -> e`` with the operator's ``top/e -> /elsewhere`` already in the
    working directory resolves outside it after the merge."""
    try:
        return any(True for _ in _disk_links(root))
    except OSError:
        return True


def maybe_hoist_single_root(
    wrapper: Path,
    *,
    overwrite: OverwritePolicy,
    err: TextIO,
) -> HoistResult:
    """If ``wrapper`` holds exactly one top-level entry, lift it to cwd.

    The entry stays in the wrapper, and a line says why, for the reasons
    :func:`_keep_reason` gives, and when it is a directory holding a symlink that
    would merge into an existing directory (:func:`_holds_a_symlink`).

    An archive read without an index is always extracted into a wrapper, so its sole
    root, counted among the members the patterns selected, is found here, with no
    metadata pass before the extraction (``unar`` avoids the extra folder too). When the
    merge runs, directories merge into existing ones, and under ``rename`` the final
    layout matches extracting directly into the wrapper's parent (:func:`_merge_move`).
    The hoist is a convenience, not a promise: it never replaces or deletes anything in
    the cwd, so when the merge would meet a collision that ``rename`` does not settle
    (any collision under ``error``, ``skip`` or ``replace``, :func:`_policy_resolves`),
    nothing is moved, a ``kept in`` line names the first such path, and the run still
    succeeds with the content in the wrapper. A destination that is the wrapper itself
    (``FILE`` in ``file/`` on a case-insensitive filesystem) is not a collision, because
    the wrapper moves aside before the merge. When the sole root shares the wrapper's
    own name, spelled the same (``src.tar.gz`` containing ``src/``), the child is
    flattened in place — the wrapper *becomes* the root, so no collision logic applies
    to it. A root whose name differs only in case is merged like any other.
    """
    if wrapper == Path(".") or wrapper.is_symlink() or not wrapper.is_dir():
        return HoistResult(wrapper)
    try:
        children = list(wrapper.iterdir())
    except OSError:
        return HoistResult(wrapper)
    if len(children) != 1:
        return HoistResult(wrapper)
    child = children[0]
    reason = _keep_reason(
        child.is_symlink(),
        lambda: child.is_dir() and not _disk_links_stay_inside(child),
    )
    dest = wrapper.parent / child.name
    # The sole root shares the wrapper's name, spelled the same, so the wrapper is
    # removed and the root takes its place under that name; otherwise the root is
    # merged into the cwd. Strings, not paths: Windows paths compare equal across
    # case, and a root spelled ``PLAIN`` in ``plain/`` must land at ``./PLAIN``.
    in_place = dest.name == wrapper.name
    # On a case-insensitive filesystem a root spelled ``FILE`` in ``file/`` has the
    # wrapper itself at ``dest``. That is not the operator's data: the wrapper moves
    # aside before the merge, so the check skips it, as the dry run does.
    if reason is None and not in_place and not _same_entry(dest, wrapper):
        try:
            clash = _first_clash(
                child.name,
                is_real_dir(child),
                dest,
                overwrite,
                _disk_listing(wrapper),
            )
        except OSError as exc:
            # The ``archivey: `` prefix: see main._parse_and_dispatch.
            print(f"archivey: hoist failed: {format_error_detail(exc)}", file=err)
            print(f"files left in {escape_path(wrapper)}/", file=err)
            return HoistResult(wrapper, ok=False, error=exc)
        if clash is not None:
            reason = f"{escape_path(clash)} already exists"
        elif _is_merge(child, dest) and _holds_a_symlink(child):
            reason = _merge_with_links_reason(dest)
    if reason is not None:
        print(f"kept in {escape_path(wrapper)}/: {reason}", file=err)
        return HoistResult(wrapper)
    result = HoistResult(dest)
    moved: dict[str, Path] = {}
    # Where the remainder is when the hoist stops: the wrapper, unless restoring it
    # failed and the remainder stayed in the aside directory.
    left_in = wrapper
    side: Path | None = None
    try:
        if in_place:
            # Sole entry named like the wrapper: step the wrapper aside so the entry
            # can take its place. One rename moves a directory whole, with its mode
            # and times, and a child of its own name inside it cannot collide. The
            # wrapper's name is free between the two renames: an empty directory
            # another process makes there in that window is replaced (POSIX
            # ``rename``), as in :func:`_merge_move`; no portable rename refuses it.
            side = free_name(wrapper, is_dir=True)
            wrapper.rename(side)
            try:
                _rename(side / child.name, dest)
                try:
                    side.rmdir()
                except BaseException:
                    # The entry holds the wrapper's name now; it goes back inside
                    # ``side`` first, so ``side`` can take that name again below.
                    try:
                        _rename(dest, side / child.name)
                    except OSError:
                        # It stays at its final name: report it there.
                        moved[child.name] = dest
                    raise
            except BaseException:
                # Leave the entry where the messages say it is: in the wrapper.
                left_in = _step_back(side, wrapper)
                raise
        else:
            # The wrapper took the first free name for the archive's stem, which can
            # be the free name a rename of the root would take (``foo`` exists, so
            # ``foo.tar`` extracts into ``foo (1)`` and its root ``foo`` must be
            # renamed). Step it aside so the merge sees the cwd a direct extraction
            # sees. The aside name is ``<wrapper> (N)``, which no rename of the root
            # spells, as the root's name differs from the wrapper's here. The root's
            # stored name can still be that name, and the merge would then move the
            # root into the wrapper itself, so :func:`_off_dest` moves it on.
            side = free_name(wrapper, is_dir=True)
            wrapper.rename(side)
            try:
                side = _off_dest(side, wrapper, dest)
                landed = _merge_move(
                    side / child.name, dest, overwrite, result, err, child.name, moved
                )
                side.rmdir()
            except BaseException:
                # Leave the remainder where the messages say it is.
                left_in = _step_back(side, wrapper)
                raise
            result.moves = Moves.of(moved, wrapper)
            result.target = landed
    except _HoistConflict as conflict:
        print(
            f"Destination already exists: {escape_path(conflict.dest)}",
            file=err,
        )
        print(
            f"hoist stopped; remaining files left in {escape_path(left_in)}/",
            file=err,
        )
        exists = FileExistsError(
            errno.EEXIST, "Destination already exists", str(conflict.dest)
        )
        return _stopped_hoist(left_in, result, moved, exists)
    except OSError as exc:
        if side is not None and side != left_in:
            exc = _named_under(exc, side, left_in)
        # The ``archivey: `` prefix: see main._parse_and_dispatch.
        print(f"archivey: hoist failed: {format_error_detail(exc)}", file=err)
        print(f"files left in {escape_path(left_in)}/", file=err)
        return _stopped_hoist(left_in, result, moved, exc)
    if result.moves is None:
        result.moves = Moves({child.name: child.name})  # in place: name unchanged
    is_dir = is_real_dir(result.target)
    # The target is the sole root's own name, which the archive chose.
    label = f"{escape_path(result.target)}{'/' if is_dir else ''}"
    result.dest_label = label
    if in_place:
        # src.tar → src/ containing src/: the wrapper is gone, the name unchanged.
        print(f"removed wrapper; content at {label}", file=err)
    else:
        print(f"moved to {label}", file=err)
    return result


def _named_under(exc: OSError, side: Path, left_in: Path) -> OSError:
    """``exc`` with the file it names under ``left_in`` where it was under ``side``,
    the folder's name during the move, which is gone when the error is shown."""
    try:
        name = left_in / Path(os.fsdecode(exc.filename)).relative_to(side)
    except (TypeError, ValueError):
        return exc  # no file name, or one outside the folder
    # ``OSError`` picks the subclass that the errno has.
    winerror = getattr(exc, "winerror", None)
    shown = OSError(exc.errno, exc.strerror, str(name), winerror, exc.filename2)
    shown.__cause__ = exc
    return shown


def _stopped_hoist(
    left_in: Path, result: HoistResult, moved: dict[str, Path], error: OSError
) -> HoistResult:
    """The failed outcome of a hoist that ``error`` stopped part-way, with the remainder in
    ``left_in``: what had moved by then is still reported where it is."""
    return HoistResult(
        left_in,
        ok=False,
        error=error,
        renamed=result.renamed,
        moves=Moves.of(moved, left_in, stopped=True),
    )


def predict_hoist(
    wrapper: Path,
    report: ExtractionReport,
    *,
    overwrite: OverwritePolicy,
    err: TextIO,
) -> HoistResult:
    """What :func:`maybe_hoist_single_root` would do after a real run, for a dry run.

    A dry run writes nothing, so there is no wrapper to look into. Its scratch tree is
    the next best thing: the run created the same directories, links and (empty) files
    there, and the report carries the entries it left at the top. A single entry is
    lifted to the wrapper's parent under its own name, as the hoist lifts it. Where that
    name exists already, the hoist would merge into it: the collisions the overwrite
    policy resolves are counted but not listed, and one it cannot resolve keeps the
    entry in the wrapper, as it does in the hoist (:func:`_first_clash`, over the
    entries the scratch tree held). The entry also stays in the wrapper for the hoist's
    other reasons, judged from the symlinks the scratch tree held, and a line says why.
    """
    tops = dry_run_top_level(report)
    if len(tops) != 1:
        return HoistResult(wrapper)
    ((name, is_dir),) = tops
    links = report._dry_run_links
    # ``links`` is ``None`` when part of the scratch tree could not be read, and the
    # hoist keeps a tree it cannot fully walk.
    reason = _keep_reason(
        links is not None and any(path == name for path, _ in links),
        lambda: (
            links is None or (is_dir and not _recorded_links_stay_inside(name, links))
        ),
    )
    dest = wrapper.parent / name
    in_place = name == wrapper.name  # by spelling, as in the hoist
    entries = report._dry_run_entries
    # ``lexists`` first: with nothing at ``dest`` there is no merge, so the entries
    # are not indexed.
    if (
        reason is None
        and not in_place
        and entries is not None
        and os.path.lexists(dest)
    ):
        try:
            clash = _first_clash(
                name, is_dir, dest, overwrite, _recorded_listing(entries)
            )
        except OSError:
            clash = None  # the real run's check meets the same error and says so
        if clash is not None:
            reason = f"{escape_path(clash)} already exists"
        elif (
            is_dir
            and is_real_dir(dest)
            and (links is None or any(path.startswith(f"{name}/") for path, _ in links))
        ):
            reason = _merge_with_links_reason(dest)
    if reason is not None:
        print(f"would keep in {escape_path(wrapper)}/: {reason}", file=err)
        return HoistResult(wrapper)
    moved = {name: dest}
    renamed = 0
    if not in_place:
        # The check above let the merge through, so ``rename`` moves each entry whose
        # name is taken to the first free one. Such a rename gets no line of its own.
        moved = {}
        renamed = _predict_merge(
            name, is_dir, dest, _recorded_listing(entries or ()), moved, {}
        )
        dest = moved[name]
    label = f"{escape_path(dest)}{'/' if is_dir else ''}"
    if in_place:
        print(f"would remove wrapper; content at {label}", file=err)
    elif os.path.lexists(dest):
        print(
            f"would move to {label}, which exists already: "
            "collisions with its contents follow --overwrite",
            file=err,
        )
    else:
        print(f"would move to {label}", file=err)
    # ``dest`` is where the root lands, a rename's free name included, as the real
    # hoist records it.
    return HoistResult(
        dest, dest_label=label, renamed=renamed, moves=Moves.of(moved, wrapper)
    )


def dry_run_top_level(report: ExtractionReport) -> tuple[tuple[str, bool], ...]:
    """A dry run's top-level entries, from the report's private field.

    One of the private ``ExtractionReport`` fields the CLI reads for ``--dry-run``;
    ``dev-docs/topics/cli.md`` §5 names them as exceptions. A dry run
    writes nothing, so nothing else can say what a real run would leave at the top of
    ``dest``."""
    return report._dry_run_top_level or ()
