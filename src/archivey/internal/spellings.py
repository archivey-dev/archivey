"""Which names of a folder the disk makes one entry, and the one spelling a run uses
for each.

A disk can keep one entry under several spellings: ``README`` and ``readme`` on a
case-insensitive volume, ``é`` composed and decomposed on every Mac volume. Each record
an extraction keeps (what it wrote, which result owns it, what a hard link can link to)
is by path, so two spellings of one entry would be two answers. :class:`Spellings`
settles that before a member is written: each name on its path is spelled as the run
first spelled that entry, so every record sees one path per entry.

The disk is asked, never guessed: a folder's rule depends on the volume, its format
options and, on Linux, a flag of the folder itself.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from archivey.internal.filters import collision_key, folded_name
from archivey.internal.logs import extraction as logger
from archivey.internal.long_paths import long_path, plain_os_error
from archivey.types import ExtractionPolicy

# Prefix of the temp files atomic FILE writes stage in the destination directory (the
# coordinator's ``_new_temp_file`` appends the run's token and a count), and of the
# scratch folder ``folder_joins`` probes a filesystem with.
# Python-level failures remove them; a removal the filesystem refuses (logged) or a hard
# kill (SIGKILL, power loss) can leave one: leftover ``.archivey-tmp-*`` files and
# directories in an extraction destination are archivey's and are safe to delete once no
# extraction is running there. Documented in docs/extracting.md; keep the value and that
# doc in sync.
TMP_PREFIX = ".archivey-tmp-"

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIR_FD_PROBE = {os.open, os.mkdir, os.rmdir, os.unlink, os.stat} <= os.supports_dir_fd


def is_entry_at(path: Path, landed: Path) -> bool:
    """Whether the ``path`` names ``landed``'s own entry under another spelling
    (``A`` reaching ``a``'s entry on a case-insensitive filesystem).

    Both must have one ``(st_dev, st_ino)``. That is one entry for a directory or for
    anything with one link. A file with several links (a hard link landed) shares it
    with its other names, so it counts as the same entry only when the two names are
    one folder (by spelling, or by identity when a caller's symlink or a case
    variant spells it differently) and one name: the same spelling, or two that fold
    alike (``_entry_fold``) and that the folder's filesystem joins
    (``folder_joins``). Other names of the file are separate links. Which spelling a
    case-insensitive filesystem keeps on a replace is its own (Linux casefold keeps
    the old one), and only a folder listing would show it, one per parked copy, which
    many copies in one folder make quadratic; this asks two ``lstat`` calls, and a
    scratch probe only for two spellings one fold joins."""
    try:
        st = os.lstat(long_path(path))
        landed_st = os.lstat(long_path(landed))
    except OSError:
        return False
    if not st.st_ino or (st.st_dev, st.st_ino) != (landed_st.st_dev, landed_st.st_ino):
        return False
    if stat.S_ISDIR(st.st_mode) or st.st_nlink == 1:
        return True
    if _entry_fold(path.name) != _entry_fold(landed.name):
        return False
    if path.parent != landed.parent and not _same_folder(path.parent, landed.parent):
        return False
    if path.name == landed.name:
        return True
    try:
        return folder_joins(landed.parent, path.name, landed.name)
    except OSError:
        # A caller runs in a ``finally``: an unanswered probe keeps the file.
        return True


def entry_at(place: Path) -> Callable[[str, os.stat_result], bool]:
    """Whether a name a walk looks at, with its ``lstat``, is the entry at ``place``
    (``is_entry_at``). Only a name with that entry's ``(st_dev, st_ino)`` is asked
    further; with none to compare (gone, or inode 0), nothing is."""
    try:
        st = os.lstat(long_path(place))
    except OSError:
        return lambda _name, _st: False
    identity = (st.st_dev, st.st_ino)

    def is_it(name: str, found: os.stat_result) -> bool:
        return (
            bool(found.st_ino)
            and (found.st_dev, found.st_ino) == identity
            and is_entry_at(Path(name), place)
        )

    return is_it


def folder_joins(folder: Path, name: str, other: str) -> bool:
    """Whether ``folder``'s filesystem makes ``name`` and ``other`` one entry.

    One fold cannot say: a case-sensitive disk keeps ``b`` and ``B`` apart, so two
    links of one file under them are two entries, and STRICT sends a case variant to
    the claimed spelling there without any filter. So this asks the disk: a fresh
    scratch folder next to the names (a Linux casefold flag is per folder and is
    inherited), ``name`` made in it, ``other`` looked up. Only a parked copy with
    several links, the same folded name and another spelling gets here. The probe
    goes by names relative to folder descriptors, so a folder near PATH_MAX answers
    as a short one. When the scratch cannot be made, or the lookup fails other than
    with "no such entry", the answer is yes: a superseded file left over rather than
    the member's file lost."""
    if not _DIR_FD_PROBE:
        return _folder_joins_by_path(folder, name, other)
    try:
        folder_fd = os.open(long_path(folder), os.O_RDONLY | _O_DIRECTORY)
    except OSError:
        return True
    probe = f"{TMP_PREFIX}{uuid.uuid4().hex}"
    try:
        try:
            os.mkdir(probe, 0o700, dir_fd=folder_fd)
        except OSError:
            return True
        # Removed from here on, whatever is raised.
        try:
            return _probe_joins(folder_fd, probe, name, other)
        finally:
            try:
                os.rmdir(probe, dir_fd=folder_fd)
            except OSError as exc:
                logger.warning(
                    "Could not remove probe folder %r: %s", str(folder / probe), exc
                )
    finally:
        os.close(folder_fd)


def _probe_joins(folder_fd: int, probe: str, name: str, other: str) -> bool:
    """``folder_joins``'s question inside its scratch folder ``probe``, by names
    relative to the folders' descriptors: an absolute path near PATH_MAX would fail a
    lookup a name alone does not. Any error but "no such entry" answers yes."""
    try:
        probe_fd = os.open(
            probe, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=folder_fd
        )
    except OSError:
        return True
    try:
        try:
            made = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
                0o600,
                dir_fd=probe_fd,
            )
        except OSError:
            return True
        try:
            os.close(made)
            try:
                os.stat(other, dir_fd=probe_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            except OSError:
                return True
            return True
        finally:
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=probe_fd)
    finally:
        os.close(probe_fd)


def _folder_joins_by_path(folder: Path, name: str, other: str) -> bool:
    """``folder_joins`` where ``dir_fd`` is missing (Windows, whose ``long_path``
    lifts the length limit): the same probe by full paths."""
    probe = folder / f"{TMP_PREFIX}{uuid.uuid4().hex}"
    try:
        os.mkdir(long_path(probe), 0o700)
    except OSError:
        return True
    try:
        made = probe / name
        try:
            fd = os.open(long_path(made), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError:
            return True
        try:
            os.close(fd)
            try:
                os.lstat(long_path(probe / other))
            except FileNotFoundError:
                return False
            except OSError:
                return True
            return True
        finally:
            with contextlib.suppress(OSError):
                os.unlink(long_path(made))
    finally:
        try:
            os.rmdir(long_path(probe))
        except OSError as exc:
            plain_os_error(exc)
            logger.warning("Could not remove probe folder %r: %s", str(probe), exc)


def _same_folder(first: Path, second: Path) -> bool:
    """Whether two folder spellings reach one folder: a caller's symlink in the
    destination (``alias`` to ``real``), or a case variant of a folder name."""
    try:
        a = os.stat(long_path(first))
        b = os.stat(long_path(second))
    except OSError:
        return False
    return bool(a.st_ino) and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


# Unicode's Default_Ignorable_Code_Point property (DerivedCoreProperties.txt), which
# Linux casefold drops from a name before comparing: ``q`` and ``q`` with a zero-width
# space or a soft hyphen are one entry there.
_DEFAULT_IGNORABLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f"
    "\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8"
    "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)


def _plain_fold(name: str) -> str | None:
    """``_entry_fold`` of a name made of nothing but plain ASCII, as almost every one
    is, or ``None`` when it needs the full fold."""
    if name.isascii() and name and "\\" not in name and not name.endswith((".", " ")):
        return name.lower()
    return None


def _entry_fold(name: str) -> str:
    """``name`` folded at least as widely as any filesystem joins names into one
    entry: case and Unicode normalization (Linux casefold, APFS), Win32's trailing
    dot and space (``collision_key`` under STANDARD), ``upper`` first for the
    letters Windows upper-cases alike and ``casefold`` keeps apart (``ı`` and ``i``),
    and without the default-ignorable code points Linux casefold drops. Too wide only
    keeps a superseded file; too narrow loses the member's."""
    plain = _plain_fold(name)
    if plain is not None:
        return plain  # What the rest gives.
    return collision_key(
        _DEFAULT_IGNORABLE.sub("", name).upper(), ExtractionPolicy.STANDARD
    )


@dataclass(frozen=True, slots=True)
class KnownFolder:
    """A folder of the destination that a member of this run was let into, whose
    physical place is where its spelling says: no symlink is on the way to it. The
    members that follow into it need not find that out again (``RunPaths``)."""

    place: str
    """Where it is, under the resolved destination."""
    identity: tuple[int, int]
    """Its ``(st_dev, st_ino)`` when it was recorded."""
    names: dict[str | tuple[int, str], str]
    """The spellings in use there (``Spellings._names``)."""
    below: int
    """Where in ``place`` the names below the destination start. The folders on the
    way are read off ``place``: a list of them for each folder of a deep chain would
    hold the depth cubed in characters."""

    def is_there(self) -> bool:
        """Whether the same folder is still at ``place``, with no symlink on the way
        below the destination: one ``lstat`` for each folder. Its identity alone would
        not show a folder above it that was moved out and replaced by a symlink to
        where it went."""
        try:
            place = self.place
            cut = place.find("/", self.below)
            while cut >= 0:
                if not stat.S_ISDIR(os.lstat(long_path(place[:cut])).st_mode):
                    return False
                cut = place.find("/", cut + 1)
            st = os.lstat(long_path(place))
        except (OSError, ValueError):
            return False
        return stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == self.identity


class Spellings:
    """The spelling this run uses for each entry it names under the destination: the
    first one it met, for every later spelling the disk makes the same entry.

    The names of a folder are looked up by a fold at least as wide as any disk's
    (``_entry_fold``), and the disk then says whether the two are one entry
    (``_same_entry``). Where it keeps a name apart from the one found, the name is
    looked up again by narrower folds, each one a rule some disk joins names by
    (``_narrower_folds``): on a Mac volume that tells case apart, ``É`` holds the wide
    fold of ``é``, and the composed ``é`` still has to be found for the decomposed one.
    So a name costs a fixed number of lookups, however many names of the folder fold
    alike.

    A spelling whose entry is gone gives way to the next one the archive uses.
    """

    def __init__(self, dest_prefix: str, dest_as_parent: str) -> None:
        """``dest_prefix`` is what a member's path starts with, and ``dest_as_parent``
        the parent of a member at the top (``_RunState``)."""
        self._prefix = dest_prefix
        self._top = dest_as_parent
        # Folder as spelled by a member -> as this run spells it.
        # It holds only while the folder is there: ``entry_gone``.
        self._folders: dict[str, str] = {dest_as_parent: dest_as_parent}
        # The last name of each folder there, as spelled by this run.
        self._folder_names: set[str] = set()
        # Where a folder physically is -> fold of a name in it -> the spelling in use.
        # The wide fold is the key by itself, a narrower one with its place in
        # ``_narrower_folds``.
        self._names: dict[str, dict[str | tuple[int, str], str]] = {}
        # The known folders, by what comes before a name in one: its spelling and the
        # separator. Forgotten with ``_folders``, and by ``RunPaths`` with its
        # resolved parents.
        self.known: dict[str, KnownFolder] = {}

    def settled_in(self, folder: KnownFolder, name: str) -> bool:
        """Whether ``name`` in ``folder`` is in the spelling this run uses, by one
        look-up: ``True`` when no earlier name folds to it, which records it, or it is
        the first that did. ``False`` leaves the question to ``settle``."""
        fold = _plain_fold(name)
        return fold is not None and folder.names.setdefault(fold, name) == name

    def names_in(self, place: str) -> dict[str | tuple[int, str], str]:
        """The spellings in use in the folder that is at ``place``, live."""
        return self._names.setdefault(place, {})

    def settle(self, path: Path, place: Callable[[str], str]) -> Path:
        """``path`` with each name under the destination in the spelling this run uses;
        ``path`` itself when that changes nothing. ``place`` gives where a folder
        physically is, so a name reached through a symlink of the caller's is the name
        in the folder it leads to."""
        text = os.fspath(path)
        if len(text) < len(self._prefix) or text in (self._prefix, "."):
            return path  # The destination itself.
        # Up to the nearest folder already settled, then down again: a loop, as a path
        # can be deeper than the recursion limit.
        pending: list[tuple[str, str]] = []
        folder, name = os.path.split(text)
        while (known := self._folders.get(folder)) is None:
            pending.append((folder, name))
            above, name = os.path.split(folder)
            if above == folder:
                return path  # Not under the destination.
            folder = above
        while True:
            settled = self._join(known, self._spelling(known, name, place))
            if not pending:
                return path if settled == text else Path(settled)
            folder, name = pending.pop()
            self._folders[folder] = known = settled
            self._folder_names.add(os.path.basename(settled))

    def entry_gone(self, path: Path) -> None:
        """The entry at ``path`` was removed. A folder of that name settled before is
        looked up again, so that the next spelling used for it is the one it is made
        with. By name alone, as a caller's symlink gives one folder several paths."""
        if path.name in self._folder_names:
            self.forget_folders()

    def forget_folders(self) -> None:
        """Look every folder up again, by the names in use."""
        self._folders = {self._top: self._top}
        self._folder_names.clear()
        self.known.clear()

    def _join(self, folder: str, name: str) -> str:
        # Not ``os.path.join``: a Windows name can look like a drive.
        if folder == self._top:
            return self._prefix + name
        return folder + os.sep + name

    def _spelling(self, folder: str, name: str, place: Callable[[str], str]) -> str:
        """The spelling to use for ``name`` in ``folder``, which is recorded."""
        names = self.names_in(place(folder))
        wide = _entry_fold(name)
        first = names.setdefault(wide, name)
        if first == name:
            return name
        free: list[str | tuple[int, str]] = []
        for key in _lookup_keys(name):
            used = names.get(key)
            if used is None:
                free.append(key)
                continue
            same = used == name or _same_entry(folder, used, name)
            if same:
                # Never left empty: the next name would take it without a question.
                names.setdefault(wide, used)
                return used
            if same is None:
                # Its entry is gone, so it goes from every fold it holds: one left
                # would be found again once ``name`` makes the entry anew.
                for held in _lookup_keys(used):
                    if names.get(held) == used:
                        del names[held]
                # A folder settled under it would keep it.
                self.forget_folders()
                free.append(key)
        for key in free:
            names[key] = name
        return name


def _lookup_keys(name: str) -> Iterator[str | tuple[int, str]]:
    """What ``Spellings`` records and looks up ``name`` by, the widest fold first."""
    yield _entry_fold(name)
    yield from enumerate(_narrower_folds(name))


def _narrower_folds(name: str) -> Iterator[str]:
    """``name`` under each rule a disk is known to join names by, for a disk that keeps
    apart two names the wide fold joins: normalization alone (APFS that tells case
    apart), case alone, one letter for one (NTFS), and both, without the
    default-ignorable code points (Linux casefold) or with them (APFS)."""
    yield unicodedata.normalize("NFC", name)
    yield "".join(up if len(up := char.upper()) == 1 else char for char in name)
    yield folded_name(_DEFAULT_IGNORABLE.sub("", name))
    yield folded_name(name)


def _same_entry(folder: str, used: str, name: str) -> bool | None:
    """Whether ``folder`` holds one entry under both names, or ``None`` when it holds
    nothing at ``used``."""
    parent = Path(folder)
    try:
        st = os.lstat(long_path(parent / used))
    except (OSError, ValueError):
        return None
    try:
        other = os.lstat(long_path(parent / name))
    except (OSError, ValueError):
        return False
    if (st.st_dev, st.st_ino) != (other.st_dev, other.st_ino):
        return False
    if st.st_ino and (stat.S_ISDIR(st.st_mode) or st.st_nlink == 1):
        return True
    # Two hard links to one file, or a disk that reports no inode number.
    return folder_joins(parent, used, name)
