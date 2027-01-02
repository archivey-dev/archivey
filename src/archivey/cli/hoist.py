"""The step after ``extract`` wrote into a wrapper folder: lift a sole root out of it.

:func:`maybe_hoist_single_root` moves a single top-level entry from the wrapper to the
wrapper's parent, whole, under the next free name where its own is taken.
:func:`predict_hoist` says what that move would do, for ``--dry-run``. Both return a
:class:`HoistResult`, whose :class:`Moves` lets the report name each entry where it
ended up.
"""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from typing import TextIO

from archivey import ExtractionReport
from archivey.cli.format import escape_path, format_error_detail
from archivey.cli.smart_dest import free_name, same_entry, spare_name


@dataclass
class HoistResult:
    """Outcome of :func:`maybe_hoist_single_root` for reporting and exit code."""

    # Where the content is: the sole root once it moved; otherwise the wrapper, or the
    # folder it became when the hoist failed and could not give it its name back.
    target: Path
    # Terminal-safe summary destination when the hoist decided it; ``None`` leaves it
    # to :func:`archivey.cli.extract_report._summary_dest_label`.
    dest_label: str | None = None
    ok: bool = True  # False → the move failed; caller exits nonzero
    error: OSError | None = None  # Why the hoist failed; set when ``ok`` is False.
    renamed: int = 0  # 1 when the root took a free name, as its own was taken
    # What the move did, so the report can name each member where it is now; ``None``
    # when the content stays in the wrapper.
    moves: Moves | None = None


@dataclass(frozen=True)
class Moves:
    """Where the hoist put the wrapper's sole entry, ``root``.

    ``landed`` is its name in the wrapper's parent after the move, or ``None`` when it
    did not move. ``left_in`` is set when the hoist failed with the entry not moved:
    the folder that holds it, which is the wrapper, or the aside directory when the
    wrapper's name could not be taken back.
    """

    root: str
    landed: str | None
    left_in: str | None = None

    def place(self, relative: str) -> str:
        """Where ``relative``, a ``/``-separated name in the wrapper, is now, from the
        wrapper's parent."""
        top, sep, rest = relative.partition("/")
        if top == self.root and self.landed is not None:
            return f"{self.landed}{sep}{rest}"
        if self.left_in is not None:
            return f"{self.left_in}/{relative}"
        return relative


def is_real_dir(path: Path) -> bool:
    """Whether ``path`` is a directory itself, not a symlink to one."""
    return path.is_dir() and not path.is_symlink()


def _step_back(side: Path, wrapper: Path) -> Path:
    """Rename ``side`` back to ``wrapper``; return where the remainder now is.

    Only while ``wrapper`` is free: the root can have landed under that name, and a
    rename onto an empty directory would replace it. When the rename does not happen,
    the remainder stays in ``side``, which is returned.
    """
    if os.path.lexists(wrapper):
        return side
    try:
        side.rename(wrapper)
    except OSError:
        return side
    return wrapper


def _open_up(path: Path) -> int | None:
    """Give the directory at ``path`` owner read, write and search permission for a
    move; return the mode to put back, or ``None`` when nothing was changed (it is
    not a directory, or already has them).

    Extraction applies a directory's stored mode when the run ends, so a hoisted
    directory can be ``0o555``. Moving it to another parent needs write permission on
    it, because its ``..`` entry changes. Without this, a non-root user's hoist failed
    where tar would have extracted.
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


def _landing(wrapper: Path, name: str, *, is_dir: bool) -> Path | None:
    """Where the wrapper's sole entry ``name`` goes in the wrapper's parent: its own
    name, or the next free ``name (N)`` when something is there. ``None`` when that
    name is too long for the filesystem.

    The wrapper's own name counts as free, in any spelling the filesystem takes for it,
    because the wrapper moves aside first (:func:`maybe_hoist_single_root`): ``src.tar``
    holding ``src/`` lands at ``src``, and with the operator's ``src`` there the wrapper
    is ``src (1)``, which is also the root's free name."""
    dest = wrapper.parent / name
    if not os.path.lexists(dest) or same_entry(dest, wrapper):
        return dest
    return free_name(dest, is_dir=is_dir, reuse=wrapper)


def _no_name_reason(wrapper: Path, name: str) -> str:
    """Why the hoist keeps an entry that :func:`_landing` has no name for."""
    return (
        f"{escape_path(wrapper.parent / name)} already exists, and its name is too long "
        "to add a number to"
    )


def _report_rename(wrapper: Path, name: str, landing: Path, err: TextIO) -> int:
    """Print the ``renamed:`` line when the root does not keep its name; return how
    many entries were renamed."""
    if landing.name == name:
        return 0
    print(
        f"renamed: {escape_path(wrapper.parent / name)} -> {escape_path(landing)}",
        file=err,
    )
    return 1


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


def maybe_hoist_single_root(wrapper: Path, *, err: TextIO) -> HoistResult:
    """If ``wrapper`` holds exactly one top-level entry, lift it to the wrapper's parent.

    An archive read without an index is always extracted into a wrapper, so its sole
    root, counted among the members the patterns selected, is found here, with no
    metadata pass before the extraction (``unar`` avoids the extra folder too).

    The entry moves whole, in one rename, under its own name or the next free one
    (:func:`_landing`). Under every ``--overwrite`` policy it replaces nothing and
    merges into nothing: the operator named no destination, so what is there stays as
    it is, and ``-d .`` is how to ask for a merge. The entry stays in the wrapper, and a
    line says why, only for the reasons :func:`_keep_reason` gives, or when its name is
    taken and too long to number.

    A root that lands on the wrapper's own name (``src.tar.gz`` holding ``src/``) takes
    the wrapper's place: the wrapper steps aside first. When the move fails, the entry
    goes back into the wrapper.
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
    is_dir = is_real_dir(child)
    reason = _keep_reason(
        child.is_symlink(), lambda: is_dir and not _disk_links_stay_inside(child)
    )
    landing = None if reason else _landing(wrapper, child.name, is_dir=is_dir)
    if landing is None:
        reason = reason or _no_name_reason(wrapper, child.name)
        print(f"kept in {escape_path(wrapper)}/: {reason}", file=err)
        return HoistResult(wrapper)
    # The label comes from the root's stored name, possibly numbered, so it is escaped.
    label = f"{escape_path(landing)}{'/' if is_dir else ''}"
    side = wrapper  # the wrapper, under the name it has during the move
    left_in = wrapper  # and under the one it has after a move that failed
    landed = False
    try:
        try:
            if same_entry(landing, wrapper):
                # The wrapper's name is free between the two renames: an empty directory
                # another process makes there in that window is replaced (POSIX
                # ``rename``); no portable rename refuses it.
                aside = free_name(wrapper, is_dir=True) or spare_name(wrapper.parent)
                wrapper.rename(aside)
                side = aside
            _rename(side / child.name, landing)
            landed = True
            side.rmdir()
        except BaseException:
            # Leave the entry where the messages say it is: in the wrapper.
            if landed:
                with contextlib.suppress(OSError):
                    _rename(landing, side / child.name)
                    landed = False
            left_in = _step_back(side, wrapper)
            raise
    except OSError as exc:
        if side != left_in:
            _name_under(exc, side, left_in)
        # The ``archivey: `` prefix: see main._parse_and_dispatch.
        print(f"archivey: hoist failed: {format_error_detail(exc)}", file=err)
        if landed:
            # It could not go back either, so it stays where it landed and the folder
            # left behind is empty.
            renamed = _report_rename(wrapper, child.name, landing, err)
            print(f"files are in {label}", file=err)
            return HoistResult(
                landing,
                dest_label=label,
                ok=False,
                error=exc,
                renamed=renamed,
                moves=Moves(child.name, landing.name),
            )
        left = f"{escape_path(left_in)}/"
        print(f"files left in {left}", file=err)
        return HoistResult(
            left_in,
            dest_label=left,
            ok=False,
            error=exc,
            moves=Moves(child.name, None, left_in.name),
        )
    renamed = _report_rename(wrapper, child.name, landing, err)
    if child.name == wrapper.name:
        # src.tar → src/ containing src/: the wrapper is gone, the name unchanged.
        print(f"removed wrapper; content at {label}", file=err)
    else:
        print(f"moved to {label}", file=err)
    return HoistResult(
        landing,
        dest_label=label,
        renamed=renamed,
        moves=Moves(child.name, landing.name),
    )


def _name_under(exc: OSError, side: Path, left_in: Path) -> None:
    """Make ``exc`` name its file under ``left_in`` where it was under ``side``, the
    folder's name during the move, which is gone when the error is shown."""
    try:
        name = left_in / Path(os.fsdecode(exc.filename)).relative_to(side)
    except (TypeError, ValueError):
        return  # no file name, or one outside the folder
    # Set in place: a new ``OSError`` with a second file name must be given a
    # ``winerror`` too, and shows "[WinError None]" where there was none.
    exc.filename = str(name)


def predict_hoist(
    wrapper: Path, report: ExtractionReport, *, err: TextIO
) -> HoistResult:
    """What :func:`maybe_hoist_single_root` would do after a real run, for a dry run.

    A dry run writes nothing, so there is no wrapper to look into. Its scratch tree is
    the next best thing: the run created the same directories, links and (empty) files
    there, and the report carries the entries it left at the top. A single entry is
    lifted to the wrapper's parent, under the name the hoist gives it, or stays in the
    wrapper for the hoist's reasons, judged from the symlinks the scratch tree held.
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
    landing = None if reason else _landing(wrapper, name, is_dir=is_dir)
    if landing is None:
        reason = reason or _no_name_reason(wrapper, name)
        print(f"would keep in {escape_path(wrapper)}/: {reason}", file=err)
        return HoistResult(wrapper)
    renamed = _report_rename(wrapper, name, landing, err)
    label = f"{escape_path(landing)}{'/' if is_dir else ''}"
    if name == wrapper.name:  # by spelling, as in the hoist
        print(f"would remove wrapper; content at {label}", file=err)
    else:
        print(f"would move to {label}", file=err)
    return HoistResult(
        landing, dest_label=label, renamed=renamed, moves=Moves(name, landing.name)
    )


def dry_run_top_level(report: ExtractionReport) -> tuple[tuple[str, bool], ...]:
    """A dry run's top-level entries, from the report's private field.

    One of the private ``ExtractionReport`` fields the CLI reads for ``--dry-run``;
    ``dev-docs/topics/cli.md`` §5 names them as exceptions. A dry run
    writes nothing, so nothing else can say what a real run would leave at the top of
    ``dest``."""
    return report._dry_run_top_level or ()
