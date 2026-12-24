"""The extraction coordinator: writes a reader's members to disk, safely.

``BaseArchiveReader.extract_all`` builds one ``ExtractionCoordinator`` per call and calls
its ``run()``. The coordinator is a **pull-based sink**: it drives the reader
(``members_report_if_available()``, ``_stream_members()``) and selects an algorithm,
rather than a push-model helper that buffers deferred link state.
Per member it applies the policy transform (and the optional user filter) to a transient
copy, runs the universal safety check on that copy, and writes FILE / DIR / SYMLINK /
HARDLINK, tracking bomb limits and per-member results.

Hardlinks (TAR ordering guarantees the source precedes its links) are resolved by one
**core** algorithm: a sequential forward pass with a conditional second pass. When a
selected link's source is not on disk (excluded by a filter or selector, or not
written), a re-readable (seekable) source gets an empty placeholder file at the link's
place in archive order, which a single second pass fills; a forward-only source is
unrecoverable and fails per ``OnError``. See the ``safe-extraction`` spec and
the Guarantees in ``dev-docs/formats/tar.md``.

The optional *planned single pass* optimization (staging an excluded source during the
first pass when a free member list exists) is deliberately not implemented here — it is an
optimization over this core, not a correctness requirement.

How a run flows, and where each step lives in ``ExtractionCoordinator`` (``# ---``
comments mark its sections):

1. **Entry point.** ``run`` calls ``_run``, under a dry run against a scratch copy of the
   destination (``archivey.internal.dry_run``). ``_run`` settles the selection and the
   progress totals, builds the ``_RunState``, and calls ``_run_pass``. However that
   ends, it then removes the staging directory, remakes symlinks of the wrong kind
   (Windows) and applies the deferred directory metadata.
2. **The first pass.** ``_run_pass`` hands each member to ``_handle_member``. A reader
   whose walk changes members after it yields them (a ZIP read from a pipe) goes
   through ``_stage_then_place`` instead: the data is staged during the walk, and the
   members are placed once it ends. A streaming pass that meets a later copy of a name
   takes the earlier copy back (``_park_earlier_copies``).
3. **One member.** ``_transform`` applies the policy, the caller's filter and the
   universal safety check. ``_write_member`` resolves a name collision
   (``_resolve_collision``) and writes the entry for its type (``_dispatch_write``),
   where ``_make_room`` / ``_prepare_destination`` apply the overwrite policy first.
   The writers report what they did to the entry already there (``_OldEntry``) at the
   filesystem call that did it, and ``_old_entry_gone`` updates the run's hardlink
   sources and placeholders from that in one place.
   ``_settle_placement`` records the collision and revises an earlier result that a
   REPLACE overwrote. ``_handling`` turns a failure into a FAILED or BLOCKED result,
   applies ``OnError`` and ``AbortOn.BLOCKED_MEMBER``, and rechecks the run's symlinks
   (``_recheck_links``). The name and collision aborts are raised where they are
   detected, as ``_AbortExtraction``, which passes through ``_handling``.
4. **The second pass.** ``_fill_held_sources`` puts each held source's bytes in the
   placeholders the first pass made for hardlinks whose source was not on disk.
5. **Filesystem helpers.** The destination root, directory creation, atomic landings
   (a temp file, then ``_swap_into_place``) and metadata.
"""

from __future__ import annotations

import bisect
import contextlib
import errno
import io
import os
import posixpath
import re
import stat
import uuid
from collections.abc import Callable, Collection, Generator, Iterator
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol, assert_never, cast

from archivey.config import DecoderLimits, ExtractionLimits
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    DiagnosticRaisedError,
    ExtractionError,
    FilterRejectionError,
    LinkTargetNotFoundError,
    LinkTargetNotFoundReason,
    NameCollisionError,
    NameRewrittenError,
    ResourceLimitError,
    _UsageTypeError,
    exception_detail,
)
from archivey.internal.birth_time import set_birth_time
from archivey.internal.bomb_tracker import (
    AlwaysStopResourceLimitError,
    BombTracker,
)
from archivey.internal.callback_scope import user_callback
from archivey.internal.caller_stop import CallerStop, as_raised_to_caller
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.dry_run import DryRun, scratch_for
from archivey.internal.file_copy_pass import FileCopyPass
from archivey.internal.filters import (
    SYMLINK_ESCAPES,
    SYMLINK_LOOPS,
    apply_name_policy,
    check_universal,
    collision_key,
    disk_spelled,
    is_rooted_link_target,
    policy_transform,
    resolve_as_replaced,
    resolve_or_raise_on_loop,
    resolves_through_itself,
    trimmed_on_windows,
)
from archivey.internal.link_watch import LinkWatch
from archivey.internal.logs import extraction as logger
from archivey.internal.long_paths import (
    long_path,
    make_dirs,
    plain,
    plain_os_error,
    utf16_length,
)
from archivey.internal.member_pass import MemberPassImpl
from archivey.internal.overrides import override
from archivey.internal.placements import Claim as _Claim, Placements
from archivey.internal.selection import CollectionSelector
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.win32_errors import (
    ERROR_FILENAME_EXCED_RANGE,
    ERROR_INVALID_NAME,
    ERROR_PATH_NOT_FOUND,
    ERROR_PRIVILEGE_NOT_HELD,
    ERROR_TOO_MANY_LINKS,
)
from archivey.internal.windows_reparse import is_link
from archivey.paths import numbered_name
from archivey.terminal import display_path, quoted
from archivey.types import (
    EXTRA_IS_FILE_COPY,
    AbortOn,
    ArchiveMember,
    ExtractionPolicy,
    ExtractionProgress,
    ExtractionResult,
    ExtractionStatus,
    MemberFilter,
    MemberType,
    NameRewrite,
    OnError,
    OverwritePolicy,
)

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

    from archivey.internal.base_reader import BaseArchiveReader
    from archivey.internal.reader_state import OperationToken
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl


_CHUNK = 1024 * 1024  # 1 MiB copy chunk

# Prefix of the temp files atomic FILE writes stage in the destination directory
# (``_new_temp_file`` appends the run's token and a count), and of the staging directory
# of a pass that stages its members (``_write_staged``: a ZIP from a pipe), and of the
# scratch folder ``_folder_joins`` probes a filesystem with. Python-level
# failures remove them; a removal the filesystem refuses (logged) or a hard kill
# (SIGKILL, power loss) can leave one: leftover ``.archivey-tmp-*`` files and
# directories in an extraction destination are archivey's and are safe to delete once no
# extraction is running there (a staging directory holds a running pipe extraction's
# only copy of its data). Documented in docs/extracting.md; keep the value and that doc
# in sync.
_TMP_PREFIX = ".archivey-tmp-"
# Names ``_new_temp_file`` tries before it gives up. A bound, not a count it is expected
# to reach: the names carry this run's own random token, so a taken one is rare.
_TEMP_ATTEMPTS = 10000
# Names a FILE or HARDLINK landing under ``OverwritePolicy.RENAME`` tries when other
# writers keep taking the next free name first (``_land_on_free_name``). Each one was
# free a moment before, so reaching the bound takes that many races lost in a row.
_LANDING_ATTEMPTS = 100

# A module attribute, not ``os.name`` at each use, so a test can take the Windows path
# on POSIX.
_WINDOWS = os.name == "nt"

# Whether ``os.symlink`` makes two kinds of link, one for a file target and one for a
# directory target (``target_is_directory``). Windows does, and a link of the wrong kind
# does not work: a file link to a directory cannot be entered. POSIX has one kind.
# Separate from ``_WINDOWS`` so a test can take this route alone on POSIX.
_DIRECTORY_LINKS = _WINDOWS


def _dir_mode_as_stored(mode: int) -> int:
    """The mode ``os.stat`` reports for a directory after ``os.chmod(path, mode)``.

    On Windows a mode carries only the read-only attribute, taken from the owner-write
    bit, and ``os.stat`` reports a directory as ``0o777`` or, read-only, ``0o555``.
    Comparing the member's mode as given would report every existing directory as
    having kept its mode there (``0o755`` against ``0o777``) when applying the
    member's would have changed nothing."""
    if not _WINDOWS:
        return mode
    return 0o777 if mode & stat.S_IWUSR else 0o555


def _link_refused_here(exc: OSError) -> bool:
    """Whether ``os.link`` failed for a reason another path, or a copy, avoids.

    ``EXDEV``: the path is on another device. Or the file is at its link-count limit
    (``_at_link_limit``).
    """
    return exc.errno == errno.EXDEV or _at_link_limit(exc)


def _at_link_limit(exc: OSError) -> bool:
    """Whether ``os.link`` failed because the file already has as many names as the
    filesystem allows.

    ``EMLINK`` (Windows: ``winerror`` 1142, ``ERROR_TOO_MANY_LINKS``). NTFS allows 1024
    names for one file, the first name included, against 65000 on ext4. Without a copy,
    an archive POSIX extracts in full would fail on Windows at the 1025th name. A copy
    holds the same bytes.
    """
    return exc.errno == errno.EMLINK or (
        getattr(exc, "winerror", None) == ERROR_TOO_MANY_LINKS
    )


def _fixed_dest(dest: Path) -> Path:
    """``dest`` as the run spells every path under it: as given, unless that spelling
    passes through an entry inside the destination (``out/L/..``), or, for a missing
    destination, through a missing folder that may turn out to be it. A member could
    replace that entry, and the same spelling would then name another directory, so
    later members would land there, on files the archive never named. Such a ``dest``
    is spelled resolved."""
    return resolve_or_raise_on_loop(dest) if resolves_through_itself(dest) else dest


def _symlink_problem(
    link_path: Path, target: str, dest_root: Path, *, replacing: bool = False
) -> str | None:
    """Why the symlink at ``link_path`` does not resolve inside ``dest_root`` now, or
    ``None`` when it does.

    Resolved through the real filesystem, so links on the way are followed. A link
    that cannot be resolved is refused: fail safe rather than crash. A symlink loop
    (found on every Python version by ``resolve_or_raise_on_loop``) is refused with
    its own message; anything else with the escape message. A loop cannot be
    resolved at all, so the loop message wins even when the target might have led
    outside ``dest_root``.

    ``replacing=True`` asks it before the link exists, while ``link_path`` still holds
    the file or symlink the link is to replace (``_write_symlink``), so that a refusal
    removes nothing. The walk starts in the same folder either way; only that entry
    changes, so on POSIX the walk follows it as the link it will be
    (``resolve_as_replaced``): one that passes through it, even to step back out with
    ``..`` (``sym a -> a/../b``), or through the symlink it replaces, goes round and is
    refused as a loop. Windows resolves links itself, and drops ``..`` from a target
    by text before it follows anything, so its own walk would not go round there.
    Instead each name of the target (``a``, ``a/..``, ``a/../b``) is resolved in turn,
    and one that reaches the entry as the resolved path or a folder above it is
    refused as a loop, so that the result matches POSIX. A walk that reaches the entry
    inside another link's target, or through the symlink it replaces, is left to the
    check made once the link has landed.
    """
    joined = link_path.parent / target
    try:
        if replacing and not _WINDOWS:
            resolved = resolve_as_replaced(joined, _replaced_by(link_path), target)
        else:
            resolved = resolve_or_raise_on_loop(joined)
    except OSError as exc:
        return SYMLINK_LOOPS if exc.errno == errno.ELOOP else SYMLINK_ESCAPES
    if resolved != dest_root and not resolved.is_relative_to(dest_root):
        return SYMLINK_ESCAPES
    if replacing and _WINDOWS:
        names = [part for part in re.split(r"[\\/]", target) if part]
        for count in range(1, len(names) + 1):
            try:
                reached = resolve_or_raise_on_loop(
                    link_path.parent.joinpath(*names[:count])
                )
            except OSError:
                continue
            for place in (reached, *reached.parents):
                if place == dest_root or not place.is_relative_to(dest_root):
                    break
                if _is_entry_at(place, link_path):
                    return SYMLINK_LOOPS
    return None


def _replaced_by(link_path: Path) -> Callable[[str, os.stat_result], bool]:
    """Whether a name a walk looks at, with its ``lstat``, is the entry at
    ``link_path`` (``_is_entry_at``), for ``resolve_as_replaced``. Only a name with
    that entry's ``(st_dev, st_ino)`` is asked further; with none to compare (gone, or
    inode 0), nothing is."""
    try:
        st = os.lstat(long_path(link_path))
    except OSError:
        return lambda _name, _st: False
    identity = (st.st_dev, st.st_ino)

    def replaced(name: str, found: os.stat_result) -> bool:
        return (
            bool(found.st_ino)
            and (found.st_dev, found.st_ino) == identity
            and _is_entry_at(Path(name), link_path)
        )

    return replaced


def _typed_os_error(
    exc: ArchiveyError | OSError, member_name: str
) -> ArchiveyError | OSError:
    """``exc``, or an ``ExtractionError`` when the archive's own name caused it.

    Two errors are properties of the name the archive chose, not of the filesystem's
    state: ``EILSEQ`` (bytes a UTF-8-only filesystem such as APFS refuses) and
    ``ENAMETOOLONG`` (a component, whole path or symlink target longer than the
    filesystem allows; the portable rewrite's ``%XX`` escapes can push a name over).
    Windows reports the same two as ``winerror`` 123 (``ERROR_INVALID_NAME``) and 206
    (``ERROR_FILENAME_EXCED_RANGE``), with errnos (``EINVAL``, ``ENOENT``) too broad to
    match on, so the Windows code is checked instead. Either can come from a link
    target as well as the name, so the messages name both. Windows also raises 1314
    (``ERROR_PRIVILEGE_NOT_HELD``) for a symlink when the process may not create one,
    which every symlink member hits the same way. The code is matched for any member,
    and today a symlink is the only write archivey makes on Windows that needs a
    privilege, so the message names symlinks as the likely cause rather than as the
    call that failed. They become a typed per-member failure. Every other ``OSError``
    stays as it is.

    A path of ``MAX_PATH`` (260) UTF-16 code units or more that a call took without the
    extended prefix fails with ``winerror`` 3 (``ERROR_PATH_NOT_FOUND``) unless the
    machine enables long paths. The coordinator gives such a path the prefix
    (``long_paths``), so this is the rest: a call it does not route, or a component
    longer than the filesystem allows. It is typed as too long only when the path in
    the error is that long and not in the extended form; a short missing path stays
    the ``FileNotFoundError`` it is.
    """
    if not isinstance(exc, OSError):
        return exc
    # ``winerror`` exists only on Windows; elsewhere it is None.
    winerror = getattr(exc, "winerror", None)
    if winerror == ERROR_PATH_NOT_FOUND and _past_max_path(exc):
        winerror = ERROR_FILENAME_EXCED_RANGE
    if exc.errno == errno.EILSEQ or winerror == ERROR_INVALID_NAME:
        message = (
            "Member name or link target cannot be represented on the destination "
            "filesystem"
        )
    elif exc.errno == errno.ENAMETOOLONG or winerror == ERROR_FILENAME_EXCED_RANGE:
        message = (
            "Member name or link target is too long for the destination filesystem"
        )
    elif winerror == ERROR_PRIVILEGE_NOT_HELD:
        message = (
            "This process does not hold a privilege the write needs; on Windows, "
            "creating a symlink needs Developer Mode or an elevated process"
        )
    else:
        return exc
    error = ExtractionError(message, member_name=member_name)
    error.__cause__ = exc
    return error


# Win32's limit on a path without the extended prefix, the terminating NUL included.
_MAX_PATH = 260


def _past_max_path(exc: OSError) -> bool:
    """Whether a file name in ``exc`` is too long for Win32 without the extended
    prefix."""
    for name in (exc.filename, exc.filename2):
        if (
            isinstance(name, str)
            and utf16_length(name) >= _MAX_PATH - 1
            and plain(name) == name
        ):
            return True
    return False


def _is_regular_file(path: Path) -> bool:
    """Whether ``path`` is a regular file itself, not a symlink to one."""
    try:
        return stat.S_ISREG(os.lstat(long_path(path)).st_mode)
    except OSError:
        return False


def _is_real_directory(path: Path) -> bool:
    """Whether ``path`` is a directory itself, not a symlink or a junction to one."""
    try:
        st = os.lstat(long_path(path))
    except (OSError, ValueError):
        return False
    return stat.S_ISDIR(st.st_mode) and not is_link(path, st)


def _leads_to_directory(path: str | os.PathLike[str], st: os.stat_result) -> bool:
    """Whether the entry at ``path`` (``st`` its ``lstat``) is a directory, or a symlink
    or a junction that resolves to one. ``lstat`` calls a junction a directory whether
    or not its target exists."""
    if is_link(path, st):
        return os.path.isdir(long_path(path))
    return stat.S_ISDIR(st.st_mode)


def _is_windows_directory_link(path: Path, st: os.stat_result) -> bool:
    """Whether the entry at ``path`` (``st`` its ``lstat``) is a Windows directory
    symlink or a junction: ``os.replace`` cannot move a file over one (access denied),
    so the landing removes it just before the move (``_replace_entry``)."""
    return is_link(path, st) and bool(
        getattr(st, "st_file_attributes", 0) & 0x10  # FILE_ATTRIBUTE_DIRECTORY
    )


def _file_identity(st: os.stat_result) -> tuple[int, int, int, int]:
    """What says a file is still the one this run wrote: its inode, size and mtime."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _remove_temp(tmp: Path, *, shares_with: Path | None = None) -> None:
    """Remove the temp file ``tmp`` that a write gave up on.

    Windows refuses to unlink a read-only file, and a member's stored mode makes its
    temp one once the metadata is applied, so a landing that then fails (the
    destination held open by another process) would leave the temp behind. Such a
    temp is made writable and removed again; when that fails too, its mode is put
    back. ``shares_with`` is another name of the same file, for a temp made as a hard
    link to it: the attribute belongs to the file, so it is put back through that
    name. Raises the ``OSError`` of a removal that still fails.

    ``ExtractionCoordinator._readonly_cleared`` handles the same Windows rule for an
    entry at a destination name; a change to how either puts the attribute back
    through another name of the file belongs in both."""
    path = long_path(tmp)
    try:
        os.unlink(path)
        return
    except PermissionError:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & stat.S_IWRITE:
            raise
    os.chmod(path, st.st_mode | stat.S_IWRITE)
    try:
        os.unlink(path)
    except OSError:
        with contextlib.suppress(OSError):
            os.chmod(path, st.st_mode)
        raise
    if shares_with is not None:
        with contextlib.suppress(OSError):
            os.chmod(long_path(shares_with), st.st_mode)


_NEW_FILE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOINHERIT", 0)
)


def _open_new_file(path: Path, mode: int) -> int:
    """Create ``path``, which must not exist, for writing; return the open fd.

    ``mode`` is the creation mode, so the umask applies to it as it does to any new
    file. The flags are ``mkstemp``'s: ``O_EXCL`` fails loudly on a name that appeared
    underneath us, ``O_NOFOLLOW`` refuses a symlink planted there, and ``O_BINARY`` /
    ``O_NOINHERIT`` matter on Windows only. The path is passed as a ``str``, so an
    error names it as a ``str`` on PyPy too, which keeps a ``Path`` there.
    """
    return os.open(os.fspath(long_path(path)), _NEW_FILE_FLAGS, mode)


def _recorded_as_spelled(path: Path, recorded: dict[Path, str]) -> bool:
    """Whether ``recorded`` holds ``path`` under the same spelling.

    A Windows path compares and hashes case-insensitively, so ``A`` is found where
    ``a`` was recorded. NTFS takes the spelling a replace gives, even onto another
    name of the same file, so a hard link ``A`` onto its source's name ``a`` must
    still land: else the disk keeps ``a`` while the result names ``A``, and a run
    that reaches the name another way (random access writes ``A`` fresh) leaves
    ``A``. A POSIX path compares by spelling already. One lookup: ``recorded`` keeps
    each path's spelling as its value, so a source with many names costs no more.
    """
    return recorded.get(path) == os.fspath(path)


def _is_entry_at(path: Path, landed: Path) -> bool:
    """Whether the parked ``path`` names ``landed``'s own entry under another spelling
    (``A`` reaching ``a``'s entry on a case-insensitive filesystem).

    Both must have one ``(st_dev, st_ino)``. That is one entry for a directory or for
    anything with one link. A file with several links (a hard link landed) shares it
    with its other names, so it counts as the same entry only when the two names are
    one folder (by spelling, or by identity when a caller's symlink or a case
    variant spells it differently) and one name: the same spelling, or two that fold
    alike (``_entry_fold``) and that the folder's filesystem joins
    (``_folder_joins``). Other names of the file are separate links. Which spelling a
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
        return _folder_joins(landed.parent, path.name, landed.name)
    except OSError:
        # Its caller runs in a ``finally``: an unanswered probe keeps the file.
        return True


def _folder_joins(folder: Path, name: str, other: str) -> bool:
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
    probe = f"{_TMP_PREFIX}{uuid.uuid4().hex}"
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
    """``_folder_joins``'s question inside its scratch folder ``probe``, by names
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
    """``_folder_joins`` where ``dir_fd`` is missing (Windows, whose ``long_path``
    lifts the length limit): the same probe by full paths."""
    probe = folder / f"{_TMP_PREFIX}{uuid.uuid4().hex}"
    try:
        os.mkdir(long_path(probe), 0o700)
    except OSError:
        return True
    try:
        made = probe / name
        try:
            fd = _open_new_file(made, 0o600)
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


_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIR_FD_PROBE = {os.open, os.mkdir, os.rmdir, os.unlink, os.stat} <= os.supports_dir_fd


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


def _entry_fold(name: str) -> str:
    """``name`` folded at least as widely as any filesystem joins names into one
    entry: case and Unicode normalization (Linux casefold, APFS), Win32's trailing
    dot and space (``collision_key`` under STANDARD), ``upper`` first for the
    letters Windows upper-cases alike and ``casefold`` keeps apart (``ı`` and ``i``),
    and without the default-ignorable code points Linux casefold drops. Too wide only
    keeps a superseded file; too narrow loses the member's."""
    return collision_key(
        _DEFAULT_IGNORABLE.sub("", name).upper(), ExtractionPolicy.STANDARD
    )


class _AbortExtraction(Exception):
    """Internal carrier for an ``abort_on`` trigger fired deep in the write path.

    The public error it wraps (``NameCollisionError`` / ``NameRewrittenError``) is an
    ``ExtractionError``, so raising it directly would be caught by the per-member
    handlers and turned into a ``FAILED`` result — the opposite of an abort. This
    carrier is a plain ``Exception``, so it passes those handlers untouched (their
    ``finally`` clauses still close streams) and ``_run()`` unwraps it at the top.
    """

    def __init__(self, error: ArchiveyError) -> None:
        super().__init__(str(error))
        self.error = error


class _NameTakenSince(Exception):
    """Under ``OverwritePolicy.SKIP``, a landing found its name taken after the
    existence check, by another writer into the same folder. The member is skipped
    as the check would have skipped it: the caller reports it ``NOT_OVERWRITTEN``.
    A plain ``Exception``, so the per-member handlers let it through to that caller.
    """


class _PassedData(io.RawIOBase):
    """Stands in for a member's data that a forward pass has already passed: reading
    it raises ``error``. The write runs up to its first read, so the overwrite policy
    decides as it would with the data there (a member it would not write does not
    fail)."""

    def __init__(self, error: ArchiveyError | OSError) -> None:
        super().__init__()
        self._error = error

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        raise self._error


def _passed_data(error: ArchiveyError | OSError) -> BinaryIO:
    """A ``_PassedData`` that raises ``error``, as the member stream it stands in for."""
    return cast("BinaryIO", _PassedData(error))


class _PartialThenError(io.RawIOBase):
    """Stands in for a member's data whose staging failed part-way under
    ``OnError.KEEP_PARTIAL`` (``_placement_data``): it reads the bytes staged before
    the failure from ``partial``, and then raises ``error``, as the stream did."""

    # A class default, so close() works on an instance whose __init__ did not run.
    _file: io.BufferedReader | None = None

    def __init__(self, partial: Path, error: ArchiveyError | OSError) -> None:
        super().__init__()
        self._partial = partial
        self._error = error

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        # Opened on the first read, inside the member's write, so a failure to open
        # it is that member's failure, handled as any read failure is.
        if self._file is None:
            self._file = open(long_path(self._partial), "rb")  # noqa: SIM115
        n = self._file.readinto(b)
        if not n:
            raise self._error
        return n

    @override
    def close(self) -> None:
        if self._file is not None:
            self._file.close()
        super().close()


class _PartialKept(Exception):
    """Under ``OnError.KEEP_PARTIAL``, a FILE write whose data failed part-way left the
    bytes written before the failure at ``path`` (``_write_file_atomic``). ``error`` is
    the failure as raised. A plain ``Exception``, so the per-member handlers let it
    through to the caller that records the result (``_write_file``)."""

    def __init__(self, path: Path, error: ArchiveyError | OSError) -> None:
        super().__init__(str(error))
        self.path = path
        self.error = error


def _wrote_at_path(result: ExtractionResult) -> bool:
    """Whether ``result``'s member left an entry of its own at ``result.path``: it was
    ``EXTRACTED``, or it ``FAILED`` and ``OnError.KEEP_PARTIAL`` kept its partial file
    there (no other ``FAILED`` result has a path)."""
    return result.path is not None and result.status in (
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.FAILED,
    )


def _report_stored_spelling(
    exc: ArchiveyError, on_disk: ArchiveMember, member: ArchiveMember
) -> None:
    """Rename ``exc`` from the spelling ``on_disk`` back to ``member``'s names.

    A check runs on the spelling that reaches disk, but an error names the member as
    it was before that spelling, so one skip does not print two names for one member.
    Each of the name and the link target moves back when the two members spell it
    differently. Two callers: after ``disk_spelled``, which writes a lone surrogate as
    its UTF-8 bytes on POSIX (under ``STRICT`` and ``STANDARD`` the name policy has
    already escaped the name, so there only the link target changes back) and drops a
    trailing dot or space from the name and a symlink's target on Windows (under
    ``STANDARD`` and ``TRUSTED``, so both can change back); and after the name
    policy's rewrite, where the name, the target or both can change back.
    """
    if exc.member_name == on_disk.name:
        exc.member_name = member.name
    if exc.link_target is not None and exc.link_target == on_disk.link_target:
        exc.link_target = member.link_target


def _rerooted_error(before: str, after: str, member_name: str) -> NameRewrittenError:
    """The error ``AbortOn.NAME_SANITIZED`` stops on when an absolute name is
    re-rooted from ``before`` to ``after``."""
    return NameRewrittenError(
        f"Absolute name re-rooted: {quoted(before)} -> {quoted(after)}",
        member_name=member_name,
    )


def _portable_error(before: str, after: str, member_name: str) -> NameRewrittenError:
    """The error ``AbortOn.NAME_SANITIZED`` stops on when the name policy rewrites
    ``before`` to the portable ``after``."""
    return NameRewrittenError(
        f"Name rewritten for portability: {quoted(before)} -> {quoted(after)}",
        member_name=member_name,
    )


def _final_members_only(
    selector: Callable[[ArchiveMember], bool],
) -> Callable[[ArchiveMember], bool]:
    """``selector`` for the members the walk will not change, and yes for the rest,
    which the pass selects provisionally (``_provisionally_selected``) and placement
    for good (``_stage_then_place``)."""

    def select(member: ArchiveMember) -> bool:
        return not member.member_state_final or selector(member)

    return select


def _provisionally_selected(
    selector: Callable[[ArchiveMember], bool], member: ArchiveMember
) -> bool:
    """Whether the pass stages a member the walk can still change, before placement
    selects it for good (``_stage_then_place``).

    A ``members=`` collection matches any name the member can end up with, so the
    data of every member it may select is staged while the stream holds it, and
    nothing is recorded as matched yet. A predicate is asked about the member as it
    is now; the data of a member it leaves out is not staged, and cannot be placed
    later.
    """
    if isinstance(selector, CollectionSelector):
        return selector.would_select(member, _possible_names(member.name))
    return selector(member)


def _possible_names(name: str) -> set[str]:
    """The names a member the walk has yet to settle can end with: a ZIP's
    directory can make ``\\`` a separator (a DOS host) and a provisional directory
    a file or a link, which drops the trailing ``/``."""
    names = {name, name.replace("\\", "/")}
    return names | {n[:-1] for n in names if n.endswith("/")}


def _until_listing_damage(
    reader: BaseArchiveReader,
    pairs: Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]],
    found: list[CorruptionError],
) -> Generator[tuple[ArchiveMember, ArchiveStreamImpl | None], None, None]:
    """``pairs``, ending quietly when the listing's own damage ends them.

    That damage is appended to ``found`` for the caller to raise once the members
    before it are done. Only the reader's walk error counts: any other error the
    pass raises propagates at once, as before. An error from the loop body never
    reaches this generator.
    """
    try:
        yield from pairs
    except CorruptionError as exc:
        if not reader._is_listing_error(exc):
            raise
        found.append(exc)


class _Closable(Protocol):
    def close(self) -> None: ...


@contextlib.contextmanager
def _closing_pass(passing: _Closable) -> Generator[None, None, None]:
    """Close ``passing`` on the way out, without letting a failed close hide an error.

    Closing the pass closes its open member stream, which can raise (an ``unrar``
    exit status maps to a typed error). With an error already leaving the loop, that
    error is the one the caller catches; the close failure rides on it as a note. On a
    clean exit, a close failure raises as itself.
    """
    try:
        yield
    except BaseException as exc:
        try:
            passing.close()
        except Exception as close_exc:  # noqa: BLE001  # kept as a note, not raised
            exc.add_note(
                "Closing the member pass also failed: "
                + exception_detail(close_exc, with_type=True)
            )
        raise
    passing.close()


@dataclass
class _HeldLink:
    """A selected hardlink the first pass made as a placeholder: an empty file at its
    place in archive order, which the second pass fills (``_fill_held_sources``).

    ``transformed`` is the policy/filter-transformed copy from the first pass: it supplies
    the on-disk identity (mode, timestamps) when the source's content lands at this
    link's path (see the ``safe-extraction`` "copy supplies the identity" rule).
    ``path`` is the name it landed on, as the run records it (``source_paths``),
    ``physical`` where that is, its parents resolved, and ``identity`` the file's
    ``(st_dev, st_ino)``. ``live`` turns False once anything else goes to ``path``
    (``_forget_source_path``). The second pass fills the name only while it is live and
    still holds that file (``_holds_placeholder``), so a later member that replaced it,
    or replaced a caller's symlink on its way, keeps what it put there. One found
    stale only because ``path`` stopped reaching it (a directory on the way became a
    file) stays live but leaves ``placeholder_at`` (``_forget_stale_source_path``):
    from then on the identity-and-empty check alone guards its fill. ``spelled_from``
    is ``transformed`` before its disk spelling, when that differs, so an error names it
    as the first pass would (``_MemberState.spelled_from``).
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


@dataclass
class _HeldSource:
    """A hardlink source with no written copy on disk, and the links made to it as
    placeholders, in archive order (``_HeldLink``)."""

    source: ArchiveMember
    links: list[_HeldLink] = field(default_factory=list)


@dataclass
class _SupersededBytes:
    """The size of a superseded FILE's content, and whether it counts toward the byte
    cap (``_RunState.superseded_bytes``)."""

    size: int
    counted: bool


@dataclass
class _Staging:
    """A member a pass that stages its members met, or one the walk lists that the
    stream never held (``missing``), on its way to placement (``_stage_then_place``).

    ``final``: the member was final when yielded, so the walk's selection already
    took it. ``staged``: its data in the staging directory, and ``staged_bytes`` what
    the bomb limits counted for it. ``counted``: it counts as an entry
    (``_stage_member``, or ``_count_entry`` at placement). ``error``: the failure that
    stopped its staging, or the failure of reading a FILE the pass did not stage
    (``_verify_unstaged``). ``refused``: its local header's name was refused, so nothing
    was staged. ``reported``: the pass reported it to ``on_progress``. ``reversed``: it
    is the current copy of its name, though the stream holds another copy after it.
    ``partial``: under ``OnError.KEEP_PARTIAL``, the bytes staged before ``error``,
    which placement writes before it raises ``error`` again. ``held_data``: the
    stream held data for a FILE the walk did not stage (``_verify_unstaged``).
    """

    member: ArchiveMember
    final: bool
    staged: Path | None = None
    staged_bytes: int = 0
    counted: bool = False
    error: ArchiveyError | OSError | None = None
    partial: Path | None = None
    refused: bool = False
    missing: CorruptionError | None = None
    reported: bool = True
    reversed: bool = False
    held_data: bool = False


@dataclass
class _RunState:
    """One ``run()``'s state: where it writes, what it has written, its tallies.

    ``_run`` builds a new one per run, so nothing carries over from an earlier run.
    """

    # The destination as given, and resolved.
    dest: Path
    dest_root: Path
    tracker: BombTracker
    reader: BaseArchiveReader
    # The symlinks this run created and the paths each one's resolution depends on,
    # so a later member that changes such a path gets them rechecked.
    links: LinkWatch
    # Every symlink this run created, by ``(st_dev, st_ino)`` -> where it physically is:
    # a member whose path goes through one is refused (``_refuse_through_run_link``).
    # The place tells whether the link is still there: once it is gone, a symlink of the
    # caller's that a dry run copies in can get its inode number
    # (``_is_run_link_entry``). A link kept as stored under TRUSTED is here too. Where
    # the filesystem reports inode 0, the link's ``_physical_key`` goes in
    # ``run_symlink_keys`` instead.
    run_symlinks: dict[tuple[int, int], Path] = field(default_factory=dict)
    run_symlink_keys: set[str] = field(default_factory=set)
    # Parent directory (as spelled) -> whether its path goes through one of
    # ``run_symlinks``, on its own components or in the resolution of a caller's
    # symlink among them. A link or directory removed clears it together with
    # ``resolved_parents`` (``_resolutions_changed``). A run link made at a name such
    # a resolution looked up clears it alone (``_record_run_symlink``).
    through_run_link: dict[str, bool] = field(default_factory=dict)
    # Progress totals; see ``_run``.
    members_total: int | None = None
    total_estimate: int | None = None
    results: list[ExtractionResult] = field(default_factory=list)
    # Running counts of EXTRACTED and BLOCKED results, kept here rather than in the
    # pass loop because a REPLACE collision, a link recheck or a streaming pass's
    # superseded copy revises an *earlier* member's result and must correct the
    # tally with it (progress reports tallies of results, not of writes attempted).
    members_extracted: int = 0
    members_blocked: int = 0
    # Result index -> output bytes counted for it, for each member counted as an entry
    # (``_count_entry``): what a streaming take-back refunds.
    counted: dict[int, int] = field(default_factory=dict)
    # Source member id -> the bytes of a FILE a take-back superseded, and whether they
    # count toward the byte cap now: while a path of ``source_paths`` holds them. The
    # last one going refunds them (``_forget_source_path``), and a hard link that
    # adopts the parked file counts them again (``_record_source_path``).
    superseded_bytes: dict[int, _SupersededBytes] = field(default_factory=dict)
    # Source member id -> the on-disk paths holding that source's content, oldest
    # first. A dict used as an ordered set: a hardlink checks and drops a path in
    # constant time, so an archive of many links to one file stays linear. Each value
    # is the key's spelling: a Windows path compares case-insensitively, so the key
    # found can be a case variant (``_recorded_as_spelled``).
    source_paths: dict[int, dict[Path, str]] = field(default_factory=dict)
    # The reverse of ``source_paths``: path -> the one source whose content it holds,
    # so forgetting a path is one lookup however many sources the run has.
    source_of: dict[Path, int] = field(default_factory=dict)
    # Path -> ``(st_dev, st_ino)`` of the file recorded there, where the filesystem
    # reports an inode: a later member can replace that file under another spelling (a
    # case variant on a case-insensitive filesystem), which ``_forget_source_path``,
    # keyed by spelling, does not see (``_drop_replaced_source_paths``).
    source_identity: dict[Path, tuple[int, int]] = field(default_factory=dict)
    # Path -> the source it held when it was forgotten, until it is recorded again. A
    # replaced or parked path is forgotten before the Windows read-only clear looks for
    # its other names, and those names are still on this source.
    forgotten_source: dict[Path, int] = field(default_factory=dict)
    # The entries this run has written under ``dest``.
    written_paths: set[Path] = field(default_factory=set)
    # O2 collision claims (``Placements``): which result owns each non-directory
    # entry this run wrote, by ``collision_key`` of its path (exact under TRUSTED) and
    # by file identity. A second member resolving to the same key is a deterministic
    # collision on every OS (not a platform-dependent silent merge), and a REPLACE
    # resolution can revise the earlier member's result. See _write_member /
    # dev-docs/decisions/0013.
    placements: Placements = field(default_factory=Placements)
    # RENAME: the last ``N`` tried per collision key of the requested name, so the
    # next member colliding on that key resumes after it instead of rescanning from
    # ``(1)``. Cleared whenever a claim is released (a freed name may be the first
    # free one again).
    rename_next: dict[str, int] = field(default_factory=dict)
    # Directories RENAME wrote under a derived name: the path the member asked for ->
    # the path it was written to. Members inside such a directory follow it there
    # (``_follow_renamed_dirs``).
    renamed_dirs: dict[Path, Path] = field(default_factory=dict)
    # Directories this run wrote: collision key of the written path -> indices of the
    # EXTRACTED results that report it. Not collision claims (directories merge, so
    # they never go in the collision map), but keyed the same way, so a directory
    # reached through a caller's symlink or by a case variant is one entry.
    # Kept so a REPLACE that removes an empty directory this run wrote can revise
    # that result to OVERWRITTEN.
    written_dirs: dict[str, list[int]] = field(default_factory=dict)
    # Under TRUSTED, whose keys keep case variants apart, the directory results of
    # ``written_dirs`` again by the directory's identity: a variant the filesystem
    # joins removes the same directory (``_settle_removed_directory``).
    dirs_by_id: dict[tuple[int, int], list[int]] = field(default_factory=dict)
    # The groups of results (a dead claim's, ``_settle_orphans``) whose entry a
    # directory took, by that directory's identity: settled whenever it is removed
    # (``_settle_removed_directory``).
    groups_by_dir: dict[tuple[int, int], list[_Claim]] = field(default_factory=dict)
    # Directory results of ``dirs_by_id`` whose directory a take-back removed, to be
    # settled once the member that took it back is handled (``_settle_orphans``).
    taken_back_dirs: list[int] = field(default_factory=list)
    # Where each directory member this run wrote physically is, by result index, so
    # taking it back (``_take_back_written``) acts on that directory even after a
    # later member re-pointed a caller's symlink on its spelled path.
    written_dir_places: dict[int, Path] = field(default_factory=dict)
    # Hardlinks made as placeholders because their source has no written copy on
    # disk, by source member id, in archive order of each source's first link
    # (``_write_hardlink``): the second pass fills them (``_fill_held_sources``).
    held: dict[int, _HeldSource] = field(default_factory=dict)
    # Each placeholder name, as recorded in ``source_paths``, -> its link, so the
    # first thing that replaces it marks the link no longer live. A placeholder whose
    # name stopped reaching it leaves this map but stays live while its file is
    # intact (``_forget_stale_source_path``); ``_is_placeholder_file`` alone guards it.
    placeholder_at: dict[Path, _HeldLink] = field(default_factory=dict)
    # Superseded copies the filesystem refused to remove, by archive name, as in
    # ``_MemberState.parked``: the next member of that name parks them again.
    unremoved: dict[str, dict[Path, int]] = field(default_factory=dict)
    # Directories ``_makedirs`` created this run, as parents of what it wrote.
    created_dirs: set[Path] = field(default_factory=set)
    # Every directory this run wrote or created, by ``_physical_key`` -> where each one
    # physically is (``_physical_path``), so a member that names one under another
    # spelling is not taken for the caller's (``_is_run_directory``).
    run_dirs: dict[str, set[Path]] = field(default_factory=dict)
    # Directory members whose ownership, mode and times wait for the end of the run
    # (``_apply_directory_metadata``): ``_physical_key`` -> where the directory physically
    # is -> the directory's identity on disk (device, inode) when it was written, the
    # number of components in that physical path relative to the root (so a deeper
    # directory sorts first, and the root itself last), and the transformed member. In
    # each key, in the order they were last written. Keyed by place, not identity: some
    # filesystems report inode 0 for every entry (``_Identity.of`` in the directory
    # reader). By the physical path, not the spelled one: two spellings through a
    # symlink of the archive's share one entry, and the metadata pass opens the
    # directory through shallower directories only, which it has not changed yet. Under
    # a casefolded key, so a removal by a case variant finds the entry
    # (``_drop_pending_dir``).
    pending_dirs: dict[str, dict[Path, tuple[tuple[int, int], int, ArchiveMember]]] = (
        field(default_factory=dict)
    )
    # ``_physical_rel``'s resolved parents, as spelled -> relative to the root with a
    # trailing ``/``. Only a symlink created, replaced or removed changes a
    # resolution, so each of those clears it (``_note_link_change`` and
    # ``_resolutions_changed``).
    resolved_parents: dict[str, str] = field(default_factory=dict)
    # The last path ``_physical_rel`` answered for, and its answer: a member asks for
    # its own destination several times. Reset with ``resolved_parents``.
    resolved_last: tuple[Path | None, str] = (None, "")
    # Names of the run's temp files (``_new_temp_file``): a random token, then a count.
    temp_token: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    temp_count: int = 0
    # ``_hardlink_chain_end``'s memo: a hard link's ``_member_id`` -> the first
    # member on its chain that is not a HARDLINK, or ``None``.
    hardlink_ends: dict[int, ArchiveMember | None] = field(default_factory=dict)
    # Member id -> the index of the result recorded for it, so a hard link can read
    # what this run did with its source (``_source_refused``).
    result_ids: dict[int, int] = field(default_factory=dict)
    # ``_source_refused``'s memo for hard-link sources this run recorded no result
    # for (a selector or filter excluded them): member id -> whether the policy would
    # refuse it.
    refusals: dict[int, bool] = field(default_factory=dict)
    # Where the platform has two kinds of symlink (``_DIRECTORY_LINKS``): each symlink
    # this run created -> the target it was created with and whether it was made a
    # directory link, so the end of the run can remake one whose target turned out
    # the other kind (``_settle_link_kinds``).
    link_kinds: dict[Path, tuple[str, bool]] = field(default_factory=dict)
    # The archive's listing, when the run has one for free, and its names folded and
    # sorted with the set of directory members' names (``_listed_directory``, built on
    # first use).
    listed: list[ArchiveMember] | None = None
    listed_names: tuple[list[str], set[str]] | None = None
    # The stored target of each tracked symlink whose target was written differently
    # (a disk spelling, Windows separators, a dry run's scratch path), by result
    # index, so a recheck error names it as listed.
    stored_targets: dict[int, str] = field(default_factory=dict)
    # Errors from removing an escaping symlink, when it was created
    # (``_write_symlink``) or rechecked: each such link is still on disk, so the
    # member's handler ends the run with the first one (``_recheck_links``).
    unremoved_links: list[OSError] = field(default_factory=list)
    # RAR file copies (``_open_written_source``). ``streaming_now`` is ``id()`` of
    # the member whose stream is being written; a file-copy source arriving then is
    # not kept by the pass (``_keep_copy_source``), and goes in ``declined``. Only
    # a declined source's file gets its identity recorded after the write
    # (``_file_identity``), by its member id and path, so a later member written
    # to the same path never vouches for it, and no other file costs a stat. A
    # copy is then copied from that file if it still matches.
    streaming_now: int | None = None
    declined: set[int] = field(default_factory=set)
    # The staging directory of a pass whose members can change once its walk ends
    # (a ZIP from a pipe, whose central directory comes last;
    # ``_REVISES_YIELDED_MEMBERS``): the pass writes each member's data there, and the
    # members are placed from it once the walk has ended (``_stage_then_place``).
    # Created on the first staged member; removed when the run ends.
    staging: Path | None = None
    written_files: dict[tuple[int, Path], tuple[int, int, int, int]] = field(
        default_factory=dict
    )

    # The string a ``dest / name`` join puts before ``name``, for ``_physical_path`` and
    # ``_callers_parent``: built by pathlib's own join, so it agrees with pathlib's
    # spelling (``""`` for ``Path(".")``, ``"/"`` for the root, ``"C:"`` for a drive).
    dest_prefix: str = field(init=False, repr=False)
    # The parent of a member at the top of the destination, as ``os.path.split`` spells
    # it: ``""`` for ``Path(".")``.
    dest_as_parent: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.dest_prefix = os.fspath(self.dest / "_")[:-1]
        self.dest_as_parent = os.path.dirname(self.dest_prefix)


class _OldEntry(Enum):
    """What a member's landing did to the entry already at its destination
    (``_MemberState.old_entry``). The writers report it where the filesystem call
    happens, and the run updates its records from it in one place
    (``_old_entry_gone``): the entry stops being a hardlink source, a held link's
    placeholder there stops being live, and on failure the earlier member's result and
    claim follow (``_write_member``)."""

    NONE = "none"
    """No entry there, or none the overwrite policy let this member replace."""
    KEPT = "kept"
    """An entry is there, left for an atomic landing (a FILE, HARDLINK or SYMLINK)
    to replace, and not replaced yet: a write that fails now leaves it, with its
    content and its records."""
    REMOVED = "removed"
    """Removed before the new entry was in place (``_prepare_destination``, or on
    Windows a landing over a directory link): a write that fails now leaves a hole."""
    REPLACED = "replaced"
    """An atomic landing put the new entry over it (``_swap_into_place``,
    ``_swap_link_into_place``)."""


@dataclass
class _MemberState:
    """What the member being handled shares with its write path, in both directions.

    The pass builds a new one per member, and the second pass one per link, so
    nothing carries over.
    """

    # The destination the member asked for, published so the per-member error
    # handler can record it on a FAILED/BLOCKED result. A collision resolved by ERROR
    # raises out of the write, which is exactly the case where the spec still requires
    # ``requested_path`` set with ``path=None``; it has to carry the collision too.
    requested_path: Path | None = None
    collided_with: Path | None = None
    # Set by ``_transform`` when reading a link's target showed the member is not a
    # link after all, so the pass yielded it with no data stream.
    retyped: bool = False
    # Set by ``_transform`` to the member before ``disk_spelled`` when the disk
    # spelling differs, so an error raised while writing can name it as listed.
    spelled_from: ArchiveMember | None = None
    # What the landing did to the entry at the member's destination, as the writers
    # report it (``_OldEntry``, ``_old_entry_gone``). Only a DIRECTORY landing and a
    # directory in the way remove an entry up front (``REMOVED``). On Windows, so does
    # a landing over a directory link, once the new entry is complete under its temp
    # name (``_replace_entry``), and a SYMLINK that is a directory link (a symlink it
    # replaced is put back if the check after landing refuses it,
    # ``_put_back_symlink``); a FILE or HARDLINK lands by a rename or a link
    # (``_swap_into_place``), a SYMLINK by a rename (``_swap_link_into_place``), and
    # replaces it only then (``REPLACED``), or, for a hardlink onto a path of its own
    # source, when ``_place_link`` takes the name over. So a failure before that leaves
    # the old content (``KEPT``), and a failure after one of the other two has taken it.
    old_entry: _OldEntry = _OldEntry.NONE
    # Whether an entry at this member's path was removed (``_old_entry_gone`` with
    # ``REMOVED``), a parked copy included (``old_entry`` leaves those out).
    # ``_make_room`` reads it to make the parent again after ``_prepare_destination``
    # removed one.
    entry_removed: bool = False
    # Intra-member progress emit while copying a FILE (None when on_progress is unset
    # or the member has no streamed body).
    emit_progress: Callable[[], None] | None = None
    # The run's claim on the entry this member's destination names now
    # (``Placements.owner``, from ``_resolve_collision``): by any spelling where the
    # answer is used, and under TRUSTED outside REPLACE and KEEP_PARTIAL the key's
    # claim. A REPLACE landing retires the claim of the file it replaces.
    owner: _Claim | None = None
    # Whether ``owner`` was claimed under this member's own key. Under TRUSTED, whose
    # keys are exact, the two then name one path (``_replaced_unrouted``).
    owner_by_key: bool = False
    # Whether the member still has to be counted as an entry, once the overwrite policy
    # lets it in, and whether it was (``_count_entry``).
    entry_due: bool = False
    entry_counted: bool = False
    # The member's data as the pass staged it (``_stage_then_place``): a FILE written
    # from it lands by renaming or linking it (``_write_file_atomic``), and its bytes
    # were counted when it was staged.
    staged: Path | None = None
    # The member's bytes were counted when the pass staged them, and its data is the
    # partial file ``OnError.KEEP_PARTIAL`` kept then: the write copies it without
    # counting it again (``_place_member``).
    precounted: bool = False
    # A streaming pass's earlier copies of this member's name, left in place while it
    # is handled so it can replace one atomically: path -> index of the superseded
    # result. See ``_park_earlier_copies``.
    parked: dict[Path, int] = field(default_factory=dict)
    # Under RENAME, the name collision resolution derived from (or kept): a FILE or
    # HARDLINK landing that finds its name taken since derives the next one from it,
    # so the numbering goes on from ``name (1)`` rather than ``name (1) (1)``.
    rename_base: Path | None = None


def hardlink_chain_end(
    reader: BaseArchiveReader,
    member: ArchiveMember,
    ends: dict[int, ArchiveMember | None],
) -> ArchiveMember | None:
    """The first member that is not a HARDLINK on ``member``'s hard-link chain, or
    ``None`` for a cycle or a dead end.

    Memoized in ``ends`` by ``_member_id`` for every link on the walked path, as
    ``BaseArchiveReader._resolve_link`` does, so a chain of N hard links costs O(N)
    lookups in total rather than O(N²). A lookup depends only on the node it starts
    at, so the links on one path share its end, and no answer changes during a run:
    ``_hardlink_direct_target`` only looks backward. Extraction and the
    ``archivey://`` file system's tree both use it, so they agree on what a hard
    link is written as (DR-23a).
    """
    path: list[int] = []
    on_path: set[int] = set()
    end: ArchiveMember | None
    current = member
    while True:
        if current.type is not MemberType.HARDLINK:
            end = current
            break
        member_id = current._member_id
        if member_id is None:
            end = None
            break
        if member_id in ends:
            end = ends[member_id]
            break
        if member_id in on_path:
            end = None
            break
        path.append(member_id)
        on_path.add(member_id)
        target = reader._hardlink_direct_target(current)
        if target is None:
            end = None
            break
        current = target
    for member_id in path:
        ends[member_id] = end
    return end


class ExtractionCoordinator:
    """Writes a reader's members safely to disk: one forward pass, then a second pass
    that fills held hardlinks' placeholders when needed. The module docstring maps its sections."""

    def __init__(
        self,
        *,
        policy: ExtractionPolicy = ExtractionPolicy.STRICT,
        overwrite: OverwritePolicy = OverwritePolicy.ERROR,
        on_error: OnError = OnError.STOP,
        on_progress: Callable[[ExtractionProgress], None] | None = None,
        selector: Callable[[ArchiveMember], bool] | None = None,
        filter: MemberFilter | None = None,
        limits: ExtractionLimits | None = None,
        ratio: DecoderLimits | None = None,
        abort_on: Collection[AbortOn] = (),
        dry_run: bool = False,
    ) -> None:
        self._policy = policy
        self._dry_run = dry_run
        self._overwrite = overwrite
        self._on_error = on_error
        self._abort_on = frozenset(abort_on)
        self._on_progress = on_progress
        # What ``on_progress`` last raised: the run stops on it (``_handling``).
        self._progress_error: BaseException | None = None
        # A predicate, never the caller's raw ``members=``: that argument may be a
        # one-shot iterable, so only the public entry point reads it, and the caller
        # passes the normalized result here.
        self._selector = selector
        self._filter = filter
        self._limits = limits if limits is not None else ExtractionLimits()
        # The ratio fields this extraction applies: the reader's ``DecoderLimits``.
        self._ratio = ratio if ratio is not None else DecoderLimits()
        # Built by each ``run()``. A test that drives a helper directly installs its
        # own.
        self._state: _RunState
        # The state of the member being handled; each pass replaces it per member.
        self._current = _MemberState()
        # Set for the length of a dry run; ``None`` on a real run.
        self._dry: DryRun | None = None
        # The reader's extract_all() pass, set by the reader before run(): this run's
        # own passes are filed under it by name, so a callback of the run (a filter,
        # on_progress, a password provider) is refused as re-entry if it calls the
        # reader, instead of running as the library's own call.
        self.pass_token: OperationToken | None = None
        # Set by the reader with ``pass_token``: raises the closed error once the
        # reader is closed (``_checkpoint``).
        self.checkpoint: Callable[[], None] | None = None
        # ``_parent``'s one-entry cache: the last path asked for, and its parent.
        self._parent_of: Path | None = None
        self._parent_path: Path | None = None
        # Set by a dry run, from its scratch tree; see ExtractionReport.
        self.dry_run_top_level: tuple[tuple[str, bool], ...] | None = None
        self.dry_run_links: tuple[tuple[str, str], ...] | None = None
        self.dry_run_entries: tuple[tuple[str, bool], ...] | None = None

    # --- entry point ---------------------------------------------------------------

    def run(
        self, reader: BaseArchiveReader, dest: str | Path
    ) -> list[ExtractionResult]:
        """Extract into ``dest``; under ``dry_run``, into a private scratch directory.

        A dry run is the same pass, not a model of it. Directories, symlinks and
        hardlinks are created for real under the scratch directory, so every check that
        consults the filesystem (a parent resolved through an earlier member's symlink,
        a link escape, a collision) behaves as it would in ``dest``. Each FILE body is
        read, decompressed, verified and counted against the limits, then discarded:
        the file itself is created empty. ``dest`` itself is checked the way a real run
        checks it and is never created or written to. What it holds already is copied
        into the scratch directory, entry by entry, as the pass reaches it
        (``DryRun.bring_in``): the entry at each component of a member's path, link
        target or hardlink source, the names a RENAME would try in its place, and one
        entry of a directory the path names. A file is copied as an empty file with
        its mode, a directory with its mode, a symlink with its target. So the
        overwrite policy, a caller's file or symlink in the way, a RENAME's free name
        and a REPLACE's emptiness check are met as in ``dest``. What that costs is a
        listing of each directory of ``dest`` the pass enters, read once, and a copy of
        each entry it names, not of everything ``dest`` holds. Paths in the results and
        in errors are reported under ``dest``, and the scratch directory is removed
        before this returns or raises. What a completed pass made directly under the
        scratch copy of ``dest``, by the run's own record of what it wrote, created or
        extracted, is kept in ``dry_run_top_level``.

        Where the scratch tree cannot stand in for ``dest``, the run says less than a
        real one would. The copy of a directory of ``dest`` always has its owner's
        read, write and search bits, so a directory there that the caller cannot
        write to, or that the run cannot list, is not refused as a real run refuses
        it, and a member that keeps such a directory's mode reports those bits too; a
        directory that cannot be listed is copied as empty, and an entry that cannot
        be copied is left out. A symlink of ``dest`` that the OS will not create in
        the scratch tree (Windows without the privilege) is copied as an empty file. A
        link target that leaves ``dest`` is resolved outside the scratch tree, so one
        that comes back into ``dest`` through a symlink outside it, or climbs above
        the directory that holds it, is refused where a real run could accept it; an
        absolute target is matched by the leading part of it that resolves to
        ``dest`` (``DryRun.target_on_disk``) and is not affected. And everything is
        written to one filesystem, so a hardlink never falls back to a copy: the bytes
        such a copy counts against ``max_extracted_bytes`` in a ``dest`` that spans a
        mount point are not counted. That filesystem is the temp directory's: where it
        folds case and ``dest``'s does not, or the other way round, a name in another
        case meets a different entry, so a case variant of a symlink the run created is
        refused in only one of the two runs (``_is_run_symlink`` asks the disk).
        """
        dest = Path(dest)
        if not self._dry_run:
            try:
                return self._run(reader, dest)
            except OSError as exc:
                plain_os_error(exc)
                raise
        named = dest
        with contextlib.suppress(OSError):  # ``_ensure_dest_root`` refuses such a dest
            dest = _fixed_dest(dest)
        with scratch_for(dest, named) as dry:
            self._dry = dry
            try:
                results = self._run(reader, dry.scratch_given)
            except OSError as exc:
                dry.rebase_os_error(exc)
                raise
            finally:
                self._dry = None
            # What the run made, from its own record of it: an entry copied in from
            # dest counts only when it is one of these (``DryRun.record``).
            state = self._state
            record = dry.record(
                (
                    *state.written_paths,
                    *state.created_dirs,
                    *(
                        r.path
                        for r in results
                        if r.status is ExtractionStatus.EXTRACTED and r.path is not None
                    ),
                )
            )
            self.dry_run_top_level = record.top_level
            self.dry_run_entries = record.entries
            self.dry_run_links = record.links
            return [dry.rebase_result(result) for result in results]

    @property
    def _on_disk(self) -> Callable[[str], str] | None:
        """``check_universal``'s ``link_target_on_disk``: set on a dry run only."""
        return self._dry.target_on_disk if self._dry is not None else None

    def _keeps_rooted_target(self, target: str) -> bool:
        """Whether a symlink to ``target`` (as stored) is written wherever it points:
        a target from the filesystem root, under ``TRUSTED`` only
        (``is_rooted_link_target``)."""
        return self._policy is ExtractionPolicy.TRUSTED and is_rooted_link_target(
            target
        )

    def _link_target_on_disk(self, target: str) -> str:
        """The target a link is created with (see ``DryRun.target_on_disk``).

        On Windows each ``/`` is written as ``\\`` first. A symlink's target is stored
        as given, and Windows resolves it with ``\\`` as the only separator, so
        ``sub/file`` would dangle there while it resolves on POSIX. Windows cannot hold
        ``/`` in a name, so the character can only mean a separator. Git for Windows
        and Node write link targets the same way.
        """
        if _WINDOWS:
            target = target.replace("/", "\\")
        return target if self._dry is None else self._dry.target_on_disk(target)

    def _shown(self, path: Path) -> Path:
        """``path`` as the caller sees it (see ``DryRun.shown``)."""
        return path if self._dry is None else self._dry.shown(path)

    def _rebase_os_error(self, exc: OSError) -> None:
        """Point a filesystem error at the paths the caller sees, in place: without the
        long-path prefix, and under a dry run at the caller's dest."""
        plain_os_error(exc)
        if self._dry is not None:
            self._dry.rebase_os_error(exc)

    def _rebase_resolved_os_error(self, exc: OSError) -> None:
        """``_rebase_os_error`` for an error that names a path built from
        ``dest_root``, the resolved dest: a real run names it so, and a dry run shows
        it under the resolved dest too."""
        plain_os_error(exc)
        if self._dry is not None:
            self._dry.rebase_os_error(exc, resolved=True)

    def _run(self, reader: BaseArchiveReader, dest: Path) -> list[ExtractionResult]:
        """Extract ``reader`` into ``dest`` (a dry run's scratch copy under ``dry_run``)
        and return the results.

        The steps: settle the selection and the progress totals, and report a
        ``members=`` entry that matched nothing when that is known before anything is
        written; create the destination root and build this run's ``_RunState``; run
        both passes (``_run_pass``); then, also when the passes raise, finish what the
        run deferred to its end (staging, symlink kinds, directory metadata); and, when
        it was not known before the passes, report a ``members=`` entry that matched
        nothing.
        """
        ratio = self._ratio
        tracker = BombTracker(
            self._limits.max_extracted_bytes,
            ratio.max_ratio,
            ratio.ratio_activation_threshold,
            self._limits.max_entries,
            source=reader,
            live_ratio_activation_threshold=ratio.live_ratio_activation_threshold,
        )

        selector = self._selector

        # Progress totals cover what this call will actually attempt: when a member list
        # is free (an upfront index) and a selector is given, totals count only the
        # selected members — so members_done can reach members_total and the byte
        # estimate matches the selected output. The user `filter` runs only during
        # extraction and cannot be pre-applied, so members it skips still count as
        # processed below. Streaming readers with no free list report None totals.
        # Inside this call's own pass, where the public peek reads nothing.
        members_report = reader._pass_totals_report()
        all_members = list(members_report) if members_report is not None else None
        # A free list that ends in damage holds only the members before it. What it
        # says no selected entry matches is not known, and the pass has to reach the
        # damage to raise it (see _run_pass).
        listing_damaged = (
            members_report is not None and members_report.error is not None
        )
        if all_members is not None and selector is not None:
            all_members = [m for m in all_members if selector(m)]
        # A members= collection whose entries all went through the free list is
        # settled now: report the entries that matched nothing before anything is
        # written or created, so a RAISE disposition refuses the call with nothing on
        # disk.
        # Without a free list the answer is known only at the end of the pass, or,
        # for a pass that stages its members, once its walk has ended and before any
        # member is placed (``_stage_then_place``).
        unmatched_pending: CollectionSelector | None = None
        # A pass that stages its members never has a free list here (its reader lists
        # nothing up front, and ``extract_all`` refuses a streaming reader whose pass
        # has started), so ``_stage_then_place`` is its only reporter: the report is
        # made once.
        assert not (reader._REVISES_YIELDED_MEMBERS and all_members is not None)
        if isinstance(selector, CollectionSelector):
            if all_members is not None and not listing_damaged:
                selector.report_unmatched(
                    reader._diagnostics_collector, reader._archive_name
                )
            elif not reader._REVISES_YIELDED_MEMBERS:
                unmatched_pending = selector
        # Created only after that report, so a refusal leaves no directory behind.
        # The spelling is settled before that, as a dry run, which creates nothing, has
        # to settle it. The directory is created as the caller spelled it.
        named = dest
        with contextlib.suppress(OSError):  # refused just below
            dest = _fixed_dest(dest)
        created_root = self._ensure_dest_root(named)
        dest_root = resolve_or_raise_on_loop(dest)
        members_total = len(all_members) if all_members is not None else None
        self._state = _RunState(
            dest=dest,
            dest_root=dest_root,
            reader=reader,
            tracker=tracker,
            members_total=members_total,
            total_estimate=self._estimate_total_bytes(all_members),
            created_dirs={dest} if created_root else set(),
            # Rechecks share the entry-count bound: a hostile archive can make each
            # member recheck every link so far, and max_entries is what bounds members.
            links=LinkWatch(dest_root, self._limits.max_entries),
            listed=all_members if _DIRECTORY_LINKS else None,
        )

        # Extract-prep: every pass enforces ListingLimits as it lists, so this only
        # decides when the listing happens. Most random-access readers list everything
        # first, so nothing is written from an archive over the limits; TAR and every
        # streaming reader list as members arrive in the one pass
        # (_list_before_extraction).
        reader._list_before_extraction()

        # The pass is driven through ``_stream_members()`` (``stream_members()`` given
        # this run's file-copy handling), which applies the selection (skipped members
        # never surface here — they are invisible to progress and results, matching the
        # totals above). When the totals pre-filtered the free
        # member list, that list is reused as an identity selector, so a user predicate
        # runs once per member (on the index) rather than once per pre-filter plus once
        # per yield; a stateful predicate still sees each member a single time. Without
        # a free list the predicate itself is passed through.
        #
        # Every pass the coordinator drives hands it a CollectionSelector
        # built here, with no bookkeeping. A selector that stream_members() builds from a
        # collection reports its own unmatched entries, and a collection built here is
        # the coordinator's, not the caller's (the hardlink second pass does the same).
        stream_selector = (
            None
            if selector is None
            else CollectionSelector(list(all_members), record=False)
            if all_members is not None
            else selector
        )

        # Explicit selection with a free member list: once every selected member has
        # been seen, stop the forward pass. Solid backends otherwise keep walking the
        # rest of the archive (and would skip-decode unread tails if positioning were
        # eager). Predicate selectors and streaming backends have no finite remaining
        # count, so they still drain.
        selected_total = (
            members_total
            if selector is not None
            and members_total is not None
            and not listing_damaged
            else None
        )

        try:
            self._run_pass(reader, stream_selector, selected_total)
        except _AbortExtraction as abort:
            # An abort_on trigger fired: no report is returned, and output already
            # written for earlier members stays on disk (same as OnError.STOP). A pass
            # that stages its members (a ZIP read from a pipe) has placed none of them
            # before its walk ends, so a stop then leaves nothing of the run in the
            # destination. Nothing partial exists for the triggering member — every
            # trigger fires before its write begins, and FILE writes land atomically
            # in any case.
            self._note_kept_partials(abort.error)
            raise abort.error from None
        # A caller's stop too: it is one way a keep-partial run ends with no report.
        except (Exception, CallerStop) as exc:
            self._note_kept_partials(as_raised_to_caller(exc))
            raise
        finally:
            # Also when the run stops early; first, while the destination root is
            # still writable (its own deferred metadata comes last).
            if self._state.staging is not None:
                self._remove_staging()
            # Links first: remaking one changes its directory, whose times come next.
            self._settle_link_kinds()
            self._settle_orphans()
            # The directories the run did write end with their stored metadata, as
            # the ones of a completed run do.
            self._apply_directory_metadata()

        if unmatched_pending is not None:
            unmatched_pending.report_unmatched(
                reader._diagnostics_collector, reader._archive_name
            )
        return self._state.results

    def _run_pass(
        self,
        reader: BaseArchiveReader,
        stream_selector: Callable[[ArchiveMember], bool] | None,
        selected_total: int | None,
    ) -> None:
        """The forward pass and the held-link second pass, appending into the results.

        Split out of ``_run()`` only so an ``abort_on`` trigger raised anywhere inside it
        has one place to unwind to; the results are filled in place because an abort
        discards them rather than returning them.
        """
        state = self._state
        copies = FileCopyPass(keep_source=self._keep_copy_source)
        # Damage that ends the listing ends this loop, not the pass: the members listed
        # before it are all written, including the hardlinks the second pass below
        # completes, and then it is raised. A hardlink only points back, so every
        # source the second pass needs is in that prefix.
        # Each pass is closed on the way out, so an error out of the loop body closes
        # the open member stream (and any unrar child) at once. CPython would close
        # an unnamed pass as soon as the error left the loop; PyPy closes a dropped
        # one only when it is collected. Binding the pass to ``pairs`` is safe only
        # because ``_closing_pass`` closes it: without that, a caller holding the
        # traceback would keep it (and the unrar child) alive on CPython too.
        listing_damage: list[CorruptionError] = []
        try:
            if reader._REVISES_YIELDED_MEMBERS:
                self._stage_then_place(reader, stream_selector, copies, listing_damage)
            else:
                members_done = 0
                # Archive name -> result index of the latest member of that name that
                # went on to be written (or tried). Random access stamps last-entry-wins
                # before the pass, so a shadowed copy reaches the SUPERSEDED branch of
                # ``_handle_member`` and is never recorded here. A streaming pass learns
                # of the later copy only when it arrives; see ``_park_earlier_copies``.
                current_by_name: dict[str, int] = {}
                pairs = _until_listing_damage(
                    reader,
                    reader._stream_members(
                        stream_selector, copies, parent=self.pass_token
                    ),
                    listing_damage,
                )
                with _closing_pass(pairs):
                    for original, stream in pairs:
                        self._handle_member(
                            original,
                            stream,
                            current_by_name=current_by_name,
                            members_done=members_done,
                        )
                        members_done += 1
                        if (
                            selected_total is not None
                            and members_done >= selected_total
                        ):
                            break
        except BaseException as exc:
            if state.held:
                self._fill_held_after(reader, exc)
            raise

        # Core second pass: fill the placeholders of hardlinks whose (re-readable)
        # source has no written copy. Only populated for a seekable source;
        # forward-only links already failed at the link during the main pass.
        if state.held:
            try:
                self._fill_held_sources(reader)
            finally:
                self._remove_placeholders()
        if listing_damage:
            raise listing_damage[0]

    def _handle_member(
        self,
        original: ArchiveMember,
        stream: BinaryIO | None,
        *,
        current_by_name: dict[str, int] | None,
        members_done: int,
        staged: Path | None = None,
        precounted: bool = False,
        entry_counted: bool = False,
        fail_with: ArchiveyError | OSError | None = None,
        report: bool = True,
    ) -> int | None:
        """Handle one member of a pass: the filter, the policy checks, the overwrite
        policy and the write, recording its result. Return the index of that result,
        or ``None`` when no result was recorded (the filter dropped the member).

        ``current_by_name`` is the pass's record of the latest written member of each
        name (``_run_pass``), or ``None`` where every member's ``is_current`` is final,
        so no earlier copy is ever taken back (``_park_earlier_copies``).
        ``members_done`` is the number of members handled before this one. ``staged``
        is the member's data as a pass staged it (``_stage_then_place``): its bytes were
        counted then, so they are not counted again. ``precounted`` says the same of a
        partial file kept while staging, which ``stream`` reads. ``entry_counted`` says
        that the member was counted as an entry while it was staged.
        ``fail_with`` fails a member the pass knows is bad, once the filter and the
        checks have let it through, for a type that reads no ``stream``.
        ``report=False`` makes no progress report for it.
        """
        state = self._state
        results = state.results
        tracker = state.tracker
        member_started = False
        recorded_index: int | None = None
        presented_name: str | None = None
        rewrites: frozenset[NameRewrite] = frozenset()
        current = self._current = _MemberState(staged=staged, precounted=precounted)

        def record(_error: object, failed: ExtractionResult) -> bool:
            nonlocal recorded_index
            if results and results[-1].member is failed.member:
                recorded_index = len(results) - 1
                self._set_result(recorded_index, failed)
            else:
                recorded_index = self._append_result(failed)
            return False

        def cleanup() -> None:
            self._close(stream)
            if current.parked:
                self._drop_parked_copies(original.name, recorded_index)

        with self._handling(
            original, kind=original.type.value, record=record, cleanup=cleanup
        ):
            if current_by_name is not None and original.is_current:
                # A copy already marked superseded takes nothing back: the backend
                # knew the current copy before listing it (a ZIP whose directory
                # lists the copies in another order than their data).
                self._park_earlier_copies(
                    original.name, current_by_name.pop(original.name, None)
                )
            # User filter sees every selected member (including non-current); the
            # is_current skip is hardwired after the filter and does not force a write
            # even if the filter returns the member.
            transformed, presented_name, rewrites = self._transform(original)
            if transformed is None:
                # Filter returned None: caller-elected exclusion — no ExtractionResult
                # (same as a selector exclusion). Still counts as processed for progress.
                pass
            elif not original.is_current:
                recorded_index = self._append_result(
                    ExtractionResult(original, None, ExtractionStatus.SUPERSEDED, None)
                )
            else:
                result_index = recorded_index = self._append_result(
                    ExtractionResult(original, None, ExtractionStatus.FAILED, None)
                )
                if current_by_name is not None:
                    current_by_name[original.name] = result_index
                if fail_with is not None and transformed.type is not MemberType.FILE:
                    raise fail_with
                # Counted as an entry only once the overwrite policy lets it in
                # (``_count_entry``): a member skipped or rejected before that does
                # not count toward max_entries.
                current.entry_due = not original.is_anti and not entry_counted
                if not original.is_anti and staged is None and not precounted:
                    tracker.start_member(original, entry=False)
                    member_started = True
                    if report:
                        current.emit_progress = self._intra_member_progress(
                            original, members_done
                        )

                written = self._write_member(
                    original, transformed, stream, result_index
                )
                self._set_result(result_index, written)

        if current.entry_counted and recorded_index is not None:
            state.counted[recorded_index] = tracker.member_bytes

        # A portable rewrite is recorded on whatever result this member ended up with,
        # including a BLOCKED/FAILED one: the rewrite happened before the outcome.
        if presented_name is not None and recorded_index is not None:
            self._set_result(
                recorded_index,
                copy_with(
                    results[recorded_index],
                    presented_name=presented_name,
                    rewrites=rewrites,
                ),
            )

        if report:
            self._report_progress(
                original,
                members_done + 1,
                tracker.member_bytes if member_started else 0,
            )
        return recorded_index

    def _intra_member_progress(
        self, member: ArchiveMember, members_done: int
    ) -> Callable[[], None] | None:
        """What ``_copy_to_fileobj`` calls after each full chunk of ``member``, or
        ``None`` when the caller asked for no progress. ``members_done`` is the number
        of members handled before this one.

        The outcome tallies are read live: they change only when a member completes,
        except that this member's REPLACE can revise an earlier result first."""
        if self._on_progress is None:
            return None
        tracker = self._state.tracker

        def emit() -> None:
            self._report_progress(member, members_done, tracker.member_bytes)

        return emit

    # --- a pass that stages its members ----------------------------------------------

    def _stage_then_place(
        self,
        reader: BaseArchiveReader,
        selector: Callable[[ArchiveMember], bool] | None,
        copies: FileCopyPass,
        listing_damage: list[CorruptionError],
    ) -> None:
        """The pass of a reader whose walk changes the members it yielded once it ends
        (``_REVISES_YIELDED_MEMBERS``: a ZIP from a pipe learns each member's type,
        mode, host and current copy only from the central directory, after the last
        member). ``safe-extraction``, "A ZIP extracted from a non-seekable source is
        settled at the end of the pass", is the contract.

        During the walk each member the selection may take is staged
        (``_stage_member``): its data goes into one private directory under the
        destination, and nothing else is written there. Once the walk has ended, the
        members are placed in listing order by ``_handle_member``, as a pass over the
        same archive from a file handles them, each FILE landing from its staged file
        by a rename or a link (``_swap_into_place``).
        """
        # A member the walk can still rename or retype is selected on what it
        # becomes, so the reader yields it whatever the selection says now.
        walk_selector = None if selector is None else _final_members_only(selector)
        staging: list[_Staging] = []
        members_done = 0
        pairs = _until_listing_damage(
            reader,
            reader._stream_members(walk_selector, copies, parent=self.pass_token),
            listing_damage,
        )
        with _closing_pass(pairs):
            for original, stream in pairs:
                # A member already final when yielded was selected by ``walk_selector``.
                entry = _Staging(original, final=original.member_state_final)
                staging.append(entry)
                if (
                    not entry.final
                    and selector is not None
                    and not _provisionally_selected(selector, original)
                ):
                    # The selection is made again on what the member becomes, at
                    # placement. Its data is not staged, and it is not counted as
                    # handled.
                    entry.reported = False
                    self._verify_unstaged(reader, entry, stream)
                    self._close(stream)
                    continue
                self._stage_member(
                    reader, entry, stream, len(staging) - 1, members_done
                )
                members_done += 1

        if listing_damage and any(
            reader._is_listing_error(error) for _, error in reader._failed_at_end
        ):
            # The walk raised for a member placement deals with: its result carries
            # the failure, unless a seekable read of the same bytes would not have
            # read the member's data either (the selection or the filter left it out,
            # the directory makes it not current, or an outcome decided before any
            # of its data was read). Then nothing reports it, as from a file.
            listing_damage.clear()

        # A current copy of a name the stream holds again later: the directory
        # reverses the two copies' order (``_placement_data``).
        later: set[str] = set()
        for entry in reversed(staging):
            name = entry.member.name
            entry.reversed = name in later and entry.member.is_current
            later.add(name)
        # The selection, made for good on what each member became. A member the walk
        # took out of the listing is not placed.
        failing = {id(member): error for member, error in reader._failed_at_end}
        yielded = {id(entry.member) for entry in staging}
        placing: list[_Staging] = []
        for entry in staging:
            member = entry.member
            if member._member_id in reader._dropped_listed or (
                not entry.final and selector is not None and not selector(member)
            ):
                self._unstage(entry, placed=False)
                continue
            placing.append(entry)
        # A member the directory lists and the stream never held.
        for member, error in reader._failed_at_end:
            if id(member) in yielded:
                continue
            if selector is not None and not selector(member):
                continue
            placing.append(_Staging(member, final=True, missing=error, reported=False))
        if isinstance(selector, CollectionSelector) and not listing_damage:
            # Every member has been offered to the selection, before any is placed,
            # as when the member list is free (``_run``).
            selector.report_unmatched(
                reader._diagnostics_collector, reader._archive_name
            )

        for entry in placing:
            self._place_member(entry, failing, members_done)
            if not entry.reported:
                members_done += 1
        if placing:
            # The outcome tallies count placed results only: one report gives them,
            # once placement ends.
            last = placing[-1]
            self._report_progress(last.member, members_done, last.staged_bytes)

    def _place_member(
        self,
        entry: _Staging,
        failing: dict[int, CorruptionError],
        members_done: int,
    ) -> None:
        """Place ``entry``'s member once the walk has ended (``_stage_then_place``), and
        drop what is left of its staged data."""
        stream, fail_with = self._placement_data(entry, failing)
        index: int | None = None
        try:
            index = self._handle_member(
                entry.member,
                stream,
                current_by_name=None,
                members_done=members_done,
                staged=entry.staged if stream is None else None,
                precounted=entry.partial is not None,
                entry_counted=entry.counted,
                fail_with=fail_with,
                report=False,
            )
        finally:
            results = self._state.results
            placed = index is not None and (
                results[index].status is ExtractionStatus.OVERWRITTEN
                or _wrote_at_path(results[index])
            )
            entry.counted = entry.counted or self._current.entry_counted
            self._unstage(entry, placed=placed)

    def _stage_member(
        self,
        reader: BaseArchiveReader,
        entry: _Staging,
        stream: BinaryIO | None,
        position: int,
        members_done: int,
    ) -> None:
        """Stage ``entry``'s member while the pass holds its data, and report it to
        ``on_progress``.

        The universal path-safety checks and the name policy run first, on the member as
        its local header names it (``_check_local_name``). A member they refuse is not
        staged; the refusal stops the run at once where ``abort_on`` or ``OnError.STOP``
        stops on it, and waits for placement otherwise. A FILE with data, or whose size
        the local header does not give, is then written to the staging directory,
        counted toward the bomb limits as any write is, but not as an entry where the
        overwrite policy looks set to keep it out (``_looks_kept_out``): placement
        counts that one if it writes it after all, and at most ``max_entries`` of them
        go uncounted (``BombTracker.start_staged``). A failure while it is written
        stops an ``OnError.STOP`` run at once, and is otherwise kept for placement, as
        is a refusal. A directory stages nothing. A FILE the walk does not stage,
        refused or empty, may still be placed as empty, and an empty file's data still
        has a CRC and a decoder to verify: its data is read here (``_verify_unstaged``),
        and a failure waits for placement, so a member that placement drops counts
        toward no limit and stops nothing, as from a file.
        """
        tracker = self._state.tracker
        original = entry.member
        started = False

        def record(error: ArchiveyError | OSError, failed: ExtractionResult) -> bool:
            if started:
                entry.error = error
            else:
                entry.refused = True
            # A failure under STOP, or a block under ``AbortOn.BLOCKED_MEMBER``, stops
            # the run now (``_stop_or_log``); anything else waits for placement, which
            # records and logs it.
            if failed.status is ExtractionStatus.FAILED:
                return not self._stops_on_failure()
            return AbortOn.BLOCKED_MEMBER not in self._abort_on

        def cleanup() -> None:
            if not started:
                self._verify_unstaged(reader, entry, stream)
            self._close(stream)

        self._current = _MemberState()
        with self._handling(
            original, kind=original.type.value, record=record, cleanup=cleanup
        ):
            self._check_local_name(original)
            if (
                original.type is MemberType.FILE
                and original.size != 0
                and not original.is_anti
            ):
                counted = tracker.start_staged(
                    original, kept_out=self._looks_kept_out(original)
                )
                started = True
                emit = self._intra_member_progress(original, members_done)
                kept: _PartialKept | None = None
                try:
                    entry.staged = self._write_staged(stream, position, emit)
                except _PartialKept as partial:
                    kept = partial
                except BaseException:
                    tracker.refund(tracker.member_bytes, entry=counted)
                    raise
                entry.counted = counted
                if kept is not None:
                    # Counted now, as a staged file is: placement copies the kept
                    # bytes without counting them again, and ``_unstage`` refunds
                    # them when the member is not placed.
                    entry.partial = kept.path
                    entry.staged_bytes = tracker.member_bytes
                    raise kept.error
                entry.staged_bytes = tracker.member_bytes
        self._report_progress(original, members_done + 1, entry.staged_bytes)

    def _verify_unstaged(
        self, reader: BaseArchiveReader, entry: _Staging, stream: BinaryIO | None
    ) -> None:
        """Read the start of a FILE the pass does not stage (its local header gives a
        size of 0, its local name was refused, or the selection waits for the directory)
        when placement may place it as empty: a size of 0, or no size yet (a streamed
        member, whose size the directory gives after the walk). A read that returns
        nothing reached the end of the data, so the CRC and decoder checks there have
        run, as a read from a file runs them; a failure waits on ``entry.error`` for
        placement, which fails the member with it if it selects the member. A read that
        returns data stops there, so a member the walk leaves out is never decoded
        further, outside the limits: ``held_data`` records it, and placement fails the
        member if the directory makes it empty. A FILE with a known non-zero size is not
        read: its data is not kept, and placement fails it for that
        (``_placement_data``).

        The reader reads it (``_unread_member_has_data``): nobody reads the member, so
        the reader may take the start without the checks a caller's read waits for,
        as the ZIP pass does for a bzip2 member, whose block it would otherwise decode
        whole."""
        member = entry.member
        if (
            stream is None
            or member.type is not MemberType.FILE
            or member.size not in (0, None)
            or member.is_anti
        ):
            return
        try:
            entry.held_data = reader._unread_member_has_data(member, stream)
        except AlwaysStopResourceLimitError:
            raise
        except (ArchiveyError, OSError) as exc:
            entry.error = exc

    def _check_local_name(self, original: ArchiveMember) -> None:
        """Run the universal checks and the name policy on ``original`` as its local
        header names it, before its data is staged (``_stage_member``).

        Raises the refusal, or ``NameRewrittenError`` (through ``_AbortExtraction``)
        under ``AbortOn.NAME_SANITIZED``. The directory can still make ``\\`` a
        separator (a DOS host), so a member is refused only when every name it can end
        with is refused, and aborted on for a rewrite only when every such name is
        rewritten. The caller's filter does not run: it runs once, at placement."""
        refusal: ExtractionError | None = None
        rewrite: NameRewrittenError | None = None
        for candidate in self._names_it_can_get(original):
            try:
                found = self._local_name_rewrite(candidate)
            except ExtractionError as exc:
                refusal = refusal or exc
                continue
            if found is None:
                return
            rewrite = rewrite or found
        if rewrite is not None:
            raise _AbortExtraction(rewrite)
        assert refusal is not None
        raise refusal

    @staticmethod
    def _names_it_can_get(original: ArchiveMember) -> list[ArchiveMember]:
        """``original`` under each name the directory can still give it: the local
        header's, and that with each ``\\`` as a separator."""
        separated = original.name.replace("\\", "/")
        if separated == original.name:
            return [original]
        return [original, original.replace(name=separated)]

    def _local_name_rewrite(self, member: ArchiveMember) -> NameRewrittenError | None:
        """The checks of ``_check_local_name`` on one name: raise its refusal, or
        return the error ``AbortOn.NAME_SANITIZED`` would stop on (``None`` when it
        would not), as ``_transform`` decides them without a filter."""
        transformed, rerooted_from = policy_transform(member, self._policy)
        self._check_universal(transformed)
        portable = apply_name_policy(transformed, self._policy)
        if portable is not transformed:
            try:
                self._check_universal(portable)
            except ExtractionError as exc:
                _report_stored_spelling(exc, portable, transformed)
                raise
        if AbortOn.NAME_SANITIZED not in self._abort_on:
            return None
        if rerooted_from is not None:
            return _rerooted_error(rerooted_from, transformed.name, member.name)
        if portable.name != transformed.name:
            return _portable_error(transformed.name, portable.name, member.name)
        return None

    def _looks_kept_out(self, original: ArchiveMember) -> bool:
        """Whether ``SKIP`` or ``ERROR`` would keep ``original`` out, by what the
        destination holds at the name its local header gives (``_make_room``): an entry
        there, or a parent that is no directory. So a second extraction into the same
        folder counts only the files it is missing, as one from a file does. Only
        ``max_entries`` waits on the answer, for a file staged and then removed, so the
        name the directory gives may differ: placement decides and counts for good. One
        of the names the directory can still give it is enough."""
        if self._overwrite not in (OverwritePolicy.SKIP, OverwritePolicy.ERROR):
            return False
        for candidate in self._names_it_can_get(original):
            try:
                named = apply_name_policy(
                    policy_transform(candidate, self._policy)[0], self._policy
                )
            except ExtractionError:
                continue
            if self._name_is_taken(self._state.dest / named.name):
                return True
        return False

    def _name_is_taken(self, path: Path) -> bool:
        """Whether an entry stands at ``path`` in the destination, or a parent of it is
        no directory."""
        if self._occupied(path):
            return True
        for parent in path.parents:
            if parent == self._state.dest:
                break
            if self._occupied(parent):
                return not os.path.isdir(long_path(parent))
        return False

    def _write_staged(
        self,
        stream: BinaryIO | None,
        position: int,
        emit_progress: Callable[[], None] | None,
    ) -> Path:
        """Write a member's data from ``stream`` to the staging directory, under its
        position in the pass (``_write_to_staging``)."""
        return self._write_to_staging(stream, str(position), emit_progress)

    def _write_to_staging(
        self,
        stream: BinaryIO | None,
        name: str,
        emit_progress: Callable[[], None] | None,
    ) -> Path:
        """Write data from ``stream`` to the staging directory under ``name``, and
        return where; on any failure nothing of it stays, except where
        ``OnError.KEEP_PARTIAL`` keeps what was written (``_keeps_partial``): then
        ``_PartialKept`` is raised with the file.

        The directory is ``.archivey-tmp-`` and a random suffix, directly under the
        destination, created private on the first call. Each file is created at the
        ordinary creation mode, which a placed file without a stored mode keeps
        (``_write_file_atomic``). A dry run creates the file empty, as it creates
        every file."""
        state = self._state
        if state.staging is None:
            staging = self._temp_sibling(state.dest)
            os.mkdir(long_path(staging), 0o700)
            state.staging = staging
        # Every check that could still skip the member has passed, so a member whose
        # recorded size is already over the ratio is refused before its data is read.
        state.tracker.check_recorded_size()
        path = state.staging / name
        fd = _open_new_file(path, 0o666)
        self._return_failed_chunks(stream)
        try:
            with os.fdopen(fd, "wb") as dst:
                self._copy_to_fileobj(
                    stream,
                    dst if self._dry is None else self._dry.sink,
                    state.tracker,
                    emit_progress=emit_progress,
                )
        except BaseException as exc:
            keep = False
            if self._keeps_partial(exc):
                with contextlib.suppress(OSError):
                    keep = os.stat(long_path(path)).st_size > 0
            if not keep:
                with contextlib.suppress(OSError):
                    os.unlink(long_path(path))
                raise
            assert isinstance(exc, (ArchiveyError, OSError))
            raise _PartialKept(path, exc) from exc
        return path

    def _placement_data(
        self, entry: _Staging, failing: dict[int, CorruptionError]
    ) -> tuple[BinaryIO | None, ArchiveyError | OSError | None]:
        """The data ``_handle_member`` places ``entry``'s member from, and the error
        that fails it where it reads none, as ``(stream, fail_with)``. A ``None``
        stream with a staged file means the staged file.

        The data stands in for what a pass over the same archive from a file reads.
        A stream that raises (``_PassedData``) raises only when the write reads it,
        so the overwrite policy decides first:

        - A member with no local entry raises the walk's error where it reads data.
        - Any other member the end of the walk fails (``_failed_at_end``) raises the
          walk's error, whatever its type and whatever it staged.
        - The current copy of a name the stream holds again after it (the directory
          reverses the two copies' order) raises ``CorruptionError`` unless it is
          empty, as the archive contradicts itself.
        - A member whose staging failed raises that failure; a link among them fails
          with it too, as its target came from the data that failed.
        - A member with a staged file is placed from it.
        - A member that needs no bytes (a directory, a link, an empty file) needs no
          data. An empty file's data was read to its end while the stream held it,
          staged or not, including a streamed one whose size the walk did not know
          (``_verify_unstaged``), so any failure of it is ``error`` above; one whose
          stream held data fails.
        - Any other member's data went by unstaged: its local header's name was
          refused, or the selection left it out during the pass.
        """
        member = entry.member
        is_file = member.type is MemberType.FILE
        missing = entry.missing
        if missing is not None:
            return (_passed_data(missing) if is_file else None), None
        failed = failing.get(id(member))
        if failed is not None:
            return (_passed_data(failed) if is_file else None), failed
        if entry.reversed and is_file and member.size != 0:
            return (
                _passed_data(
                    CorruptionError(
                        f"The archive's directory makes {quoted(member.name)} the "
                        "current copy of its name, though the stream holds a later "
                        "copy",
                        member_name=member.name,
                    )
                ),
                None,
            )
        if entry.error is not None:
            if is_file and entry.partial is not None:
                return cast(
                    "BinaryIO", _PartialThenError(entry.partial, entry.error)
                ), None
            if is_file:
                return _passed_data(entry.error), None
            return None, entry.error if member.type is MemberType.SYMLINK else None
        if entry.staged is not None or not is_file:
            return None, None
        if member.size == 0:
            if entry.held_data:
                return (
                    _passed_data(
                        CorruptionError(
                            f"{quoted(member.name)} holds data past its recorded "
                            "size of 0",
                            member_name=member.name,
                        )
                    ),
                    None,
                )
            return io.BytesIO(), None
        why = (
            "its local header's name was refused"
            if entry.refused
            else "the archive's directory changed the member"
        )
        return (
            _passed_data(
                ExtractionError(
                    f"The data of {quoted(member.name)} was passed before {why}, "
                    "and was not kept",
                    member_name=member.name,
                )
            ),
            None,
        )

    def _unstage(self, entry: _Staging, *, placed: bool) -> None:
        """Remove ``entry``'s staged file if it is still there, and stop counting what
        the bomb limits counted for it: its bytes, and its entry too if it was
        ``counted`` and its member was not ``placed`` (a link is placed without its
        data). The archive-wide ratio keeps its bytes: they were decoded. A partial file
        ``OnError.KEEP_PARTIAL`` kept while staging is removed too, as placement copied
        it; its bytes and entry are
        refunded unless the member was ``placed`` (its partial file landed)."""
        partial, entry.partial = entry.partial, None
        if partial is not None:
            if not placed:
                self._state.tracker.refund(entry.staged_bytes, entry=entry.counted)
            with contextlib.suppress(OSError):
                os.unlink(long_path(partial))
        staged = entry.staged
        if staged is None:
            return
        entry.staged = None
        if not os.path.lexists(long_path(staged)):
            # Landed: it is the member's file now.
            return
        self._state.tracker.refund(
            entry.staged_bytes, entry=entry.counted and not placed
        )
        with contextlib.suppress(OSError):
            os.chmod(long_path(staged), stat.S_IREAD | stat.S_IWRITE)
        with contextlib.suppress(OSError):
            os.unlink(long_path(staged))

    def _remove_staging(self) -> None:
        """Remove the staging directory and whatever is left in it, when the run ends.
        Each entry is made writable first, as a stored mode can leave a staged file
        read-only, which Windows refuses to remove. A removal the filesystem refuses
        leaves the directory, with a warning naming it: it is safe to delete."""
        state = self._state
        staging = state.staging
        if staging is None:
            return
        state.staging = None
        root = long_path(staging)
        try:
            with os.scandir(root) as entries:
                names = [entry.name for entry in entries]
            for name in names:
                path = os.path.join(root, name)
                with contextlib.suppress(OSError):
                    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
                os.unlink(path)
            os.rmdir(root)
        except OSError as exc:
            self._rebase_os_error(exc)
            logger.warning(
                "Could not remove %r, where the members were staged before the "
                "archive's directory was read: %s",
                str(self._shown(staging)),
                exc,
            )

    # --- a streaming pass's earlier copies of a name -------------------------------

    def _park_earlier_copies(self, name: str, earlier: int | None) -> None:
        """Park every earlier non-directory copy of ``name`` still on disk for the
        member of that name now being handled (streaming only): result ``earlier``,
        taken back now, and any an earlier take-back could not remove, unless another
        member has since replaced it under its own claim. A superseded directory is
        never parked; see ``_supersede_written_copy``.

        Random access never writes a shadowed copy; a streaming pass finds out only
        when the later copy arrives. A parked path counts as free (``_occupied``,
        ``_prepare_destination``), so the member replaces it atomically under any
        overwrite policy, and ``_drop_parked_copies`` removes the rest afterwards.
        """
        state = self._state
        parked = self._current.parked
        for path, index in state.unremoved.pop(name, {}).items():
            claim = state.placements.at_path(path, self._claimed_key(path))
            if claim is not None and claim.result_index == index:
                parked[path] = index
                self._release_claim(path)
        if earlier is not None:
            self._supersede_written_copy(earlier)

    def _supersede_written_copy(self, index: int) -> None:
        """Take back an earlier copy of a name the archive holds again (streaming only).

        The earlier result becomes ``SUPERSEDED`` here, before the later copy is
        filtered: random access supersedes it whatever then happens to the later copy.
        Its file is parked (see ``_park_earlier_copies``). Its claim, its place in the
        hardlink source map and its bomb-limit counts are released now. A hardlink
        already made to it is its own directory entry and stays, and its bytes stay
        counted against the byte cap while it holds them. A directory is removed now,
        where it was written, if it is empty and still this run's; one that other
        members were written into stays, as their parent, as it would in random access,
        and one that is gone is left gone. A held hardlink's placeholder is parked as a
        file is, and the second pass no longer fills it. An error recorded on the
        earlier result is dropped with it: random access never tried that copy.
        """
        self._take_back_written(index)
        prior = self._state.results[index]
        # Built new, not derived with ``copy_with``: only the name rewrite stays, as
        # random access never tried to place this copy, and a field added to
        # ``ExtractionResult`` later is left out here by default.
        self._set_result(
            index,
            ExtractionResult(
                prior.member,
                None,
                ExtractionStatus.SUPERSEDED,
                None,
                presented_name=prior.presented_name,
                rewrites=prior.rewrites,
            ),
        )

    def _take_back_written(self, index: int) -> None:
        """Undo what result ``index`` put on disk and counted, for a member a streaming
        pass wrote and must now handle otherwise (``_supersede_written_copy``); the
        caller records its new result.

        A file is parked in ``_current``. A directory is removed where it was written
        (``written_dir_places``), never where its name leads now, and only while it is
        empty and still this run's. The claim, hardlink-source entries and bomb-limit
        counts are released.
        """
        state = self._state
        prior = state.results[index]
        path = prior.path
        if _wrote_at_path(prior) and path is not None and path in state.written_paths:
            claim = state.placements.at_path(path, self._claimed_key(path))
            # Where the copy was written: ``path`` no longer leads there once a later
            # member replaced a caller's symlink on its way.
            physical = claim.physical if claim is not None else path
            self._release_claim(path)
            self._forget_source_path(path)
            if prior.member.type == MemberType.DIRECTORY:
                # Removed where it was written, and only while that is still this
                # run's directory: ``path`` may lead somewhere else by now, through
                # a caller's symlink a later member re-pointed.
                place = state.written_dir_places.get(index, path)
                # Random access never writes the superseded copy, so its metadata
                # is not applied, whether or not the directory stays as a parent.
                # Found from where it was written too: the directory ``path`` leads
                # to now keeps its own.
                self._drop_pending_dir(place)
                on_disk = long_path(place)
                try:
                    st = os.lstat(on_disk)
                except OSError:
                    st = None
                # No archive input makes ``place`` a directory the run did not write:
                # every later member that changes it leaves a file, a symlink or
                # the run's own directory. Asking ``_is_run_directory`` (``place``
                # is recorded in ``run_dirs``) only guards against a later change to
                # this code; it does not see another process replacing the
                # directory at that path, which threat model §1 leaves out of scope.
                if (
                    st is not None
                    and stat.S_ISDIR(st.st_mode)
                    and self._is_run_directory(place, st)
                ):
                    with contextlib.suppress(OSError):  # not empty: members under it
                        os.rmdir(on_disk)
                        state.written_paths.discard(path)
                        # A later link may take the name (``_record_run_symlink``).
                        self._resolutions_changed()
                        # What was recorded on it is settled once the member that
                        # took it back is handled, which may make it again.
                        self._defer_removed_directory(st, taken_back=index)
                else:
                    # Gone, or no longer the directory this run wrote: nothing of
                    # this copy is left there to take back.
                    state.written_paths.discard(path)
            else:
                state.written_paths.discard(path)
                if claim is None or claim.result_index != index:
                    # Parked only while the entry still holds this copy's claim.
                    # A later member replaced it otherwise, and its claim is
                    # retired or that member's: a file under another spelling
                    # (``A`` over ``a`` on a case-insensitive filesystem), or a
                    # directory that landed over it. Parked, that member's entry
                    # would count as free for the next copy (a file swapped over a
                    # directory), and a link to this copy would take it for this
                    # copy's bytes (``_parked_copy_of``).
                    pass
                else:
                    if physical != path and physical != self._physical_path(path):
                        # The later copy lands where ``path`` leads now, so it does
                        # not replace this one: the copy is parked where it is, and
                        # removed with the other parked copies
                        # (``_drop_parked_copies``).
                        path = physical
                    self._current.parked[path] = index
        if index in state.counted:
            member_bytes = state.counted.pop(index)
            source_id = prior.member.member_id
            # Whether another directory entry still holds the earlier copy's content: a
            # hardlink made to it before the later copy arrived, even where a member
            # of another name has replaced the copy itself since (``c``, ``hard h ->
            # c``, ``C``, ``c``). A held link's placeholder holds none.
            kept = source_id in state.source_paths and source_id not in state.held
            if prior.member.type is MemberType.FILE:
                state.superseded_bytes[source_id] = _SupersededBytes(member_bytes, kept)
            state.tracker.refund(0 if kept else member_bytes)

    def _drop_parked_copies(self, name: str, result_index: int | None) -> None:
        """Remove each parked copy of ``name`` unless the member just handled, recorded
        at ``result_index``, landed on it.

        A removal the filesystem refuses is logged, not raised: this runs in a
        ``finally``, where raising would replace the member's own error. The entry is
        then still the run's own, so it goes back into ``written_paths`` (an anti-item
        can still delete it) and into the collision map (a different name on the same
        key still collides with it), and is held in ``unremoved`` for the next member
        of the same name. Its claim points at its ``SUPERSEDED`` result, which
        ``_mark_overwritten`` leaves as it is.
        """
        state = self._state
        parked, self._current.parked = self._current.parked, {}
        latest = state.results[result_index] if result_index is not None else None
        # Only a path the member wrote: an anti-item also reports EXTRACTED at its
        # name, but writes nothing there.
        landed = (
            latest.path
            if latest is not None
            and _wrote_at_path(latest)
            and latest.path in state.written_paths
            else None
        )
        for path, index in parked.items():
            # The same entry under another spelling (``A`` over a parked ``a`` on a
            # case-insensitive filesystem) is the member's own: removing it would
            # leave the member EXTRACTED with nothing on disk.
            if landed is not None:
                if path == landed:
                    continue
                if _is_entry_at(path, landed):
                    continue
            if os.path.islink(long_path(path)):
                self._note_link_change(path)
            try:
                with self._readonly_cleared(path, ours=True):
                    os.unlink(long_path(path))
            except FileNotFoundError:
                state.written_paths.discard(path)
            except OSError as exc:
                self._rebase_os_error(exc)
                logger.warning(
                    "Could not remove superseded %r: %s", str(self._shown(path)), exc
                )
                state.written_paths.add(path)
                self._claim(path, index)
                state.unremoved.setdefault(name, {})[path] = index
            else:
                state.written_paths.discard(path)
                self._forget_source_path(path)

    # --- selection / transform -----------------------------------------------------

    def _as_written(
        self, original: ArchiveMember, transformed: ArchiveMember
    ) -> ArchiveMember:
        """``transformed``, or the SYMLINK it is written as when ``original`` is a hard
        link to a symlink member, through any number of hard links.

        A hard link to a symlink is a second name for the symlink itself, which is what
        GNU tar creates. So the member is written as a symlink with the same target, read
        from its own directory, and goes through the same checks as any symlink. It runs
        after the caller's filter, which sees the HARDLINK the archive lists, and only
        when the filter kept it a HARDLINK.
        """
        if (
            original.type is not MemberType.HARDLINK
            or transformed.type is not MemberType.HARDLINK
        ):
            return transformed
        direct = self._hardlink_chain_end(self._state.reader, original)
        if (
            direct is None
            or direct.type is not MemberType.SYMLINK
            or direct.link_target is None
        ):
            return transformed
        return transformed.replace(
            type=MemberType.SYMLINK,
            link_target=direct.link_target,
            link_target_member=direct.link_target_member,
        )

    def _hardlink_chain_end(
        self, reader: BaseArchiveReader, member: ArchiveMember
    ) -> ArchiveMember | None:
        """:func:`hardlink_chain_end`, memoized for this run."""
        return hardlink_chain_end(reader, member, self._state.hardlink_ends)

    def _transform(
        self, original: ArchiveMember
    ) -> tuple[ArchiveMember | None, str | None, frozenset[NameRewrite]]:
        """Policy transform and user filter on a transient copy, then the universal check
        on the result.

        Returns ``(member_to_write, presented_name, rewrites)`` — the member is ``None``
        if the user filter skipped it, ``presented_name`` is the full name before a
        safety rewrite (the absolute-name re-root or the portable-name policy) when one
        reaches disk, else ``None``, and ``rewrites`` names each safety rewrite that
        reached disk (empty exactly when ``presented_name`` is ``None``). Raises a
        ``FilterRejectionError`` on a universal violation."""
        # The re-root comes before the filter so the filter sees the name that would be
        # written, as it already sees the policy's permission changes, and a filter
        # need not strip roots itself under STANDARD or TRUSTED. Whether the re-root
        # counts as a rewrite is decided after the filter, like the portable one: a
        # member the filter drops or renames never reaches disk under the re-rooted name.
        transformed, rerooted_from = policy_transform(original, self._policy)
        rerooted_name = transformed.name
        # The filter runs before the universal check, so it sees every member, the
        # unsafe ones included, and can rename one to something safe. Whatever it
        # returns is what gets checked and written.
        if self._filter is not None:
            # The copy keeps what ``original`` waits on (``ArchiveMember.replace``), so
            # the filter is told, as a predicate is, when the walk can still change the
            # member (``member_state_final``): it may see the member again.
            with user_callback():
                filtered = self._filter(transformed)
            # The filter is user code, so it may have closed the reader.
            self._checkpoint()
            if filtered is None:
                return None, None, frozenset()
            if not isinstance(filtered, ArchiveMember):
                # A caller bug, so a TypeError that ends the call rather than a
                # per-member result; it names what came back, which the attribute
                # error from the first use of it did not.
                raise _UsageTypeError(
                    f"filter= must return an ArchiveMember or None, not "
                    f"{type(filtered).__name__} (for member {quoted(original.name)})"
                )
            transformed = filtered
            if transformed.name != rerooted_name:
                rerooted_from = None  # the filter chose this name; it is not a rewrite
        transformed = self._as_written(original, transformed)
        # Read after `_as_written`: a hard link to a symlink is now the SYMLINK it is
        # a second name for, which copies no bytes and gets the symlink checks below.
        kept_hardlink = (
            original.type is MemberType.HARDLINK
            and transformed.type is MemberType.HARDLINK
        )
        # The checks run on the name that reaches disk; the name policy below runs on
        # the stored one, so its escape of a lone surrogate is the same on every OS.
        self._check_universal(transformed)
        if kept_hardlink and self._source_refused(original):
            raise FilterRejectionError(
                "Hardlink target was refused",
                member_name=original.name,
                link_target=original.link_target,
            )
        reader = self._state.reader
        if self._needs_target_read(original, transformed):
            # A symlink whose target the format keeps in member data and nothing has
            # read yet (`read_link_targets=False`), or one whose read failed and was
            # reported as damaged, which leaves it unresolved: this read raises the
            # fault again and fails the member. The selector and the filter have now
            # both accepted it, with `link_target=None`, so reading it here is the
            # read the caller asked for (`archive-reading`, "Link targets stored as
            # member data are read only when configured").
            reader._read_link_target_on_request(original)
            if original.type is not MemberType.SYMLINK:
                # The data showed the member is not a link: a reparse-flagged member
                # whose data is no reparse buffer, re-typed to its fallback as listing
                # would have. Everything above decided on a member that did not exist,
                # so decide again on the real one, the filter included.
                self._current.retyped = True
                return self._transform(original)
            if original.link_target is not None:
                # The filter decided on a link with no target. Decide again with the
                # target, so a filter that rewrites targets (`sanitize_names`) sees
                # it, and the link gets the outcome it gets when listing read the
                # target. The target is now set, so this runs once.
                return self._transform(original)
        # Portable-name policy on the FINAL name — after the user filter, so a filter rename
        # is checked too, and TRUSTED keeps faithful bytes. Reserved names, ':' and a segment
        # of only dots/spaces are rejected; a trailing dot/space (STRICT) or
        # non-representable byte is rewritten to a portable spelling, recorded on the
        # result so the rename is not silent.
        if rerooted_from is not None and AbortOn.NAME_SANITIZED in self._abort_on:
            raise _AbortExtraction(
                _rerooted_error(rerooted_from, transformed.name, original.name)
            )
        portable = apply_name_policy(transformed, self._policy)
        if portable is not transformed:
            # The rewrite can change which directories the path passes through: a
            # "\\" becomes a separator, and "foo. /x" becomes "foo/x". The parent
            # checked above is then not the parent written to, so check again. A
            # symlink "foo" that leaves the destination is refused here.
            try:
                self._check_universal(portable)
            except ExtractionError as exc:
                _report_stored_spelling(exc, portable, transformed)
                raise
        on_disk = disk_spelled(portable)
        if on_disk is not portable:
            self._current.spelled_from = portable
        reroot_rewrite = (
            frozenset({NameRewrite.REROOTED})
            if rerooted_from is not None
            else frozenset()
        )
        if portable.name == transformed.name:
            return on_disk, rerooted_from, reroot_rewrite
        # The pre-rewrite spelling is the caller filter's output when there is one, which
        # is why it cannot be reconstructed from ``member.name`` and ``path`` alone.
        if AbortOn.NAME_SANITIZED in self._abort_on:
            raise _AbortExtraction(
                _portable_error(transformed.name, portable.name, original.name)
            )
        # After a re-root, the stored name is the one the caller will recognise.
        return (
            on_disk,
            rerooted_from or transformed.name,
            reroot_rewrite | {NameRewrite.PORTABLE_NAME},
        )

    def _source_refused(self, link: ArchiveMember) -> bool:
        """Whether the member a HARDLINK gets its bytes from was refused, so the link
        is refused too.

        A hard link's target is a member name, never a path, so it gets no path check
        of its own (``check_universal``); but the second pass can write a refused
        source's bytes under the link's name. So a link is refused when its source is,
        in both access modes and at every policy.

        The source is ``link_target_member``, the end of the link chain (symlinks
        included). A refused link in the middle of the chain does not refuse this one,
        which does not use that link's name. A chain that ends at a SYMLINK refuses
        nothing: that symlink has no target (``_as_written`` wrote the link as any
        symlink that has one), the link copies no bytes, and ``_write_hardlink`` fails
        it as a link to a non-file. Hard links point only backward, so this run has
        already reached the source. When it recorded a result for it, ``BLOCKED`` is a
        refusal and anything else is not: the caller's filter decides through the name
        it gave the source. A source with no result was left out by the selector or the
        filter, and the policy's own steps run on it as listed (``_policy_refuses``).
        The caller's filter does not run on it, since a member the selector left out
        was never meant to reach the filter. A refused source's links are refused; any
        other source left out is recovered by the second pass, or fails the link on a
        forward-only stream (``_write_hardlink``).
        """
        state = self._state
        source = link.link_target_member
        if source is None or source._member_id is None:
            # No source: `_write_hardlink` fails the link as not found.
            return False
        if source.type is MemberType.SYMLINK:
            # A targetless symlink: no bytes to refuse.
            return False
        member_id = source._member_id
        index = state.result_ids.get(member_id)
        if index is not None:
            return state.results[index].status is ExtractionStatus.BLOCKED
        refused = state.refusals.get(member_id)
        if refused is None:
            # Memoized, so N links to one excluded source run its checks once.
            refused = state.refusals[member_id] = self._policy_refuses(source)
        return refused

    def _policy_refuses(self, member: ArchiveMember) -> bool:
        """Whether this run's policy would refuse ``member`` as listed, without the
        caller's filter: the absolute-name re-root, the universal checks and the name
        policy, as ``_transform`` runs them. Only a ``FilterRejectionError`` is a
        refusal; a member whose parent cannot be resolved has failed, not been refused.
        ``member`` is the end of a link chain and not a link itself, which
        ``_as_written`` never rewrites, so this skips that step. The check goes
        through ``_check_universal``, so a dry run copies in what dest holds along
        the very name it checks, which a link's own target does not name when the
        link names another link."""
        # The transform's permission rewrite does not change what is refused: only
        # its name, re-rooted as every written name is, matters here.
        candidate, _ = policy_transform(member, self._policy)
        try:
            self._check_universal(candidate)
            portable = apply_name_policy(candidate, self._policy)
            if portable is not candidate:
                self._check_universal(portable)
        except FilterRejectionError:
            return True
        except ExtractionError:
            return False
        return False

    def _check_universal(self, member: ArchiveMember) -> None:
        """``check_universal`` on the disk spelling, against the run's resolved
        destination, reporting the stored names.

        Every name that reaches disk is checked here first, so a dry run copies in
        what dest holds along it here (``DryRun.bring_in``), before anything of the
        pass looks at the scratch tree there."""
        on_disk = disk_spelled(member)
        if self._dry is not None:
            self._dry.bring_in(on_disk)
        try:
            check_universal(
                on_disk,
                self._state.dest_root,
                link_target_on_disk=self._on_disk,
                show_os_error=self._rebase_resolved_os_error,
                # The run resolved it once, at its start (``_RunState.dest_root``).
                dest_resolved=True,
                rooted_link_targets=self._policy is ExtractionPolicy.TRUSTED,
            )
        except ExtractionError as exc:
            if on_disk is not member:
                _report_stored_spelling(exc, on_disk, member)
            raise

    @staticmethod
    def _needs_target_read(original: ArchiveMember, transformed: ArchiveMember) -> bool:
        """Whether a link about to be written still needs its target read.

        Only a current symlink the caller's filter left targetless and whose target
        nobody has looked for yet: a superseded member is not written, and a target the
        filter supplied is the one to write.
        """
        return (
            original.type is MemberType.SYMLINK
            and original.is_current
            and original.link_target is None
            and not original._link_target_resolved
            and transformed.link_target is None
        )

    # --- per-member write ----------------------------------------------------------

    def _write_member(
        self,
        original: ArchiveMember,
        transformed: ArchiveMember,
        stream: BinaryIO | None,
        result_index: int,
    ) -> ExtractionResult:
        """Write a member that ``_transform`` accepted, and return its result for the
        caller to record.

        An anti-item deletes what this run wrote at its name instead
        (``_apply_anti_item``). Anything else gets its destination from collision
        resolution, is written by ``_dispatch_write``, and has its collision recorded
        by ``_settle_placement``. A write that fails after it removed an entry this run
        wrote revises that entry's result to ``OVERWRITTEN`` before the error
        propagates.
        """
        requested = self._state.dest / transformed.name
        self._current.requested_path = requested
        target = self._follow_renamed_dirs(
            requested, is_dir=transformed.type == MemberType.DIRECTORY
        )
        self._refuse_through_run_link(transformed, target)

        if original.is_anti:
            return copy_with(
                self._apply_anti_item(original, target), requested_path=requested
            )

        dest_path, prior, collided_with = self._resolve_collision(
            original, transformed, target
        )
        # Stashed for the failure handler: an ERROR-policy collision becomes a FAILED
        # result built there, and it has to carry the collision too.
        self._current.collided_with = collided_with

        try:
            result = self._dispatch_write(
                original, transformed, stream, dest_path, result_index
            )
        except _NameTakenSince:
            result = ExtractionResult(
                original, None, ExtractionStatus.NOT_OVERWRITTEN, None
            )
        except (ArchiveyError, OSError):
            # A write that failed once the old entry was gone (removed up front, or
            # replaced by a landing before a later step failed) has still taken the
            # earlier member's content, so that member's result must stop reporting
            # it EXTRACTED. Under TRUSTED no prior claim is routed: retiring the
            # owner's claim makes it an orphan, whose result and tenants
            # ``_settle_orphans`` revises once the entry is found gone (``b``, ``B``,
            # ``sym B -> b``: the copy ``B`` takes back is ``b``'s entry, removed before
            # the link is refused as a loop). One that failed before (``KEPT``) leaves
            # the entry, its result and its claim as they were. This member's own
            # result is recorded by the caller's handler.
            if self._current.old_entry in (_OldEntry.REMOVED, _OldEntry.REPLACED):
                self._mark_overwritten(prior or self._replaced_unrouted())
                if self._retire_owner():
                    # The name is free again for a later RENAME.
                    self._state.rename_next.clear()
            raise

        return self._settle_placement(
            result,
            requested=requested,
            target=target,
            prior=prior,
            collided_with=collided_with,
            transformed=transformed,
            result_index=result_index,
        )

    def _settle_placement(
        self,
        result: ExtractionResult,
        *,
        requested: Path,
        target: Path,
        prior: _Claim | None,
        collided_with: Path | None,
        transformed: ArchiveMember,
        result_index: int,
    ) -> ExtractionResult:
        """``result`` with its collision recorded, once the claims and earlier results
        it affects are updated. Both passes; the caller records what it returns.

        ``requested`` is the path the member asked for, ``target`` the path collision
        resolution started from: ``requested`` moved under a renamed directory
        (``_follow_renamed_dirs``), or ``requested`` itself."""
        # Record the intended destination. A REPLACE merge into a prior path is not a
        # rename, so it reports the actual (merged) path; every other outcome reports the
        # member's own intended destination, so RENAME shows up as requested_path != path.
        if prior is not None and _wrote_at_path(result):
            requested_path = result.path
        else:
            requested_path = requested
        if (
            result.requested_path is not requested_path
            or result.collided_with is not collided_with
        ):
            result = copy_with(
                result, requested_path=requested_path, collided_with=collided_with
            )

        # A REPLACE that actually landed leaves the earlier member's content gone. Revise
        # that member's already-recorded result to OVERWRITTEN so the merge is visible in
        # ``results`` instead of two members both reporting EXTRACTED at one path. A
        # partial file ``OnError.KEEP_PARTIAL`` kept landed as well.
        if _wrote_at_path(result):
            self._mark_overwritten(prior or self._replaced_unrouted())
            # A directory that landed over a file: the file's claim goes with it.
            # Any other member that lands retires it when it claims its own path
            # (``_register_collision_key`` -> ``Placements.land``).
            if transformed.type == MemberType.DIRECTORY:
                self._retire_owner()
            if transformed.type == MemberType.DIRECTORY and result.path is not None:
                self._record_written_dir(result.path, result_index)
                self._state.written_dir_places[result_index] = self._physical_path(
                    result.path
                )
                # Written under a derived name rather than merged into a prior path:
                # members inside it follow it there.
                if prior is None and result.path != target:
                    self._state.renamed_dirs[requested] = result.path

        self._register_collision_key(transformed, result, result_index)
        return result

    def _dispatch_write(
        self,
        original: ArchiveMember,
        transformed: ArchiveMember,
        stream: BinaryIO | None,
        dest_path: Path,
        result_index: int,
    ) -> ExtractionResult:
        """Write ``transformed`` at ``dest_path``, the path collision resolution gave
        it, with the writer for its type, and return its result. A symlink this writes
        is tracked in ``links``, so a later member that moves what it resolves through
        gets it rechecked."""
        written_paths = self._state.written_paths
        # Directories and links are placed directly, with no stream read and no
        # swap, so this is their last chance to see a close() from a callback.
        self._checkpoint()
        if transformed.type == MemberType.DIRECTORY:
            return self._write_directory(original, transformed, dest_path)

        if transformed.type == MemberType.SYMLINK:
            result = self._write_symlink(original, transformed, dest_path)
        elif transformed.type == MemberType.HARDLINK:
            result = self._write_hardlink(
                original, transformed, dest_path, result_index
            )
        elif transformed.type == MemberType.FILE:
            result = self._write_file(original, transformed, stream, dest_path)
        else:
            # MemberType.OTHER is rejected by check_universal; nothing else should
            # reach here.
            raise ExtractionError(
                f"Unsupported member type {transformed.type!r}",
                member_name=transformed.name,
            )
        if _wrote_at_path(result):
            assert result.path is not None
            written_paths.add(result.path)
            if (
                transformed.type == MemberType.SYMLINK
                and transformed.link_target is not None
            ):
                self._record_run_symlink(result.path)
                on_disk = self._link_target_on_disk(transformed.link_target)
                if not self._keeps_rooted_target(transformed.link_target):
                    self._state.links.track(result.path, on_disk, result_index)
                else:
                    # A link kept as stored may lead out already, so it is not
                    # rechecked: it stays wherever a later member makes it resolve
                    # (threat model, O22's exception). Its creation is
                    # still a change, so a link made before it whose walk passes
                    # through its path is rechecked, and removed if it now leads out.
                    # A link made after it is checked through it when it is made.
                    self._state.links.note_untracked(result.path)
                if on_disk != transformed.link_target:
                    # An error names the target as stored, not with the separators
                    # or dry-run path written to disk.
                    self._state.stored_targets[result_index] = transformed.link_target
                spelled_from = self._current.spelled_from
                if spelled_from is not None and spelled_from.link_target is not None:
                    self._state.stored_targets[result_index] = spelled_from.link_target
        return result

    def _write_directory(
        self, original: ArchiveMember, transformed: ArchiveMember, dest_path: Path
    ) -> ExtractionResult:
        """Create the directory ``transformed`` at ``dest_path``, or merge it into the
        directory there. Its mode and times wait for the end of the run
        (``_defer_directory_metadata``); a directory the caller already had keeps its
        own."""
        existed = self._occupied(dest_path)
        callers = self._is_callers_directory(dest_path)
        self._check_entry_room()
        if not self._make_room_for_parents(
            transformed, dest_path
        ) or not self._prepare_destination(transformed, dest_path):
            return ExtractionResult(
                original, None, ExtractionStatus.NOT_OVERWRITTEN, None
            )
        self._count_entry()
        try:
            self._makedirs(dest_path, transformed)
        except FileExistsError as exc:
            # A non-directory took the name after the existence check, as for the
            # other landings (``_taken_after_check``). Only this call: a parent
            # that turned into a file is not this member's name being taken.
            if not self._taken_after_check(dest_path, atomic=False):
                raise
            raise self._refusal(dest_path, transformed) from exc
        kept_mode: int | None = None
        if callers:
            # A directory the caller already had, the destination root included
            # (a `./` member): it keeps its own mode and times. Applying the
            # member's would widen a private 0o700 directory to the policy's
            # 0o755, or to a world-writable 0o777 under STANDARD. GNU tar has
            # the same rule as --no-overwrite-dir.
            wanted = self._effective_mode(transformed)
            current = stat.S_IMODE(os.stat(long_path(dest_path)).st_mode)
            if wanted is not None and _dir_mode_as_stored(wanted) != current:
                kept_mode = current
        else:
            self._defer_directory_metadata(dest_path, transformed)
        if not existed:
            self._state.written_paths.add(dest_path)
            self._note_run_directory(dest_path)
        return ExtractionResult(
            original,
            dest_path,
            ExtractionStatus.EXTRACTED,
            None,
            kept_mode=kept_mode,
        )

    def _make_room(
        self,
        original: ArchiveMember,
        transformed: ArchiveMember,
        dest_path: Path,
        *,
        atomic: bool,
        swaps: bool = False,
    ) -> ExtractionResult | None:
        """Apply the OverwritePolicy at ``dest_path`` (``_declined``), count the member
        as an entry (``_count_entry``) and create its parents; the result if the policy
        declines, else ``None``.

        A parent that is a real directory, the common case, needs neither
        ``_make_room_for_parents`` nor ``_makedirs``, so one ``lstat`` answers for
        both. The parents are still created when ``_prepare_destination`` removed an
        entry, because the parent can be reached through it (by a caller's link
        ``s -> a/..``)."""
        self._check_entry_room()
        parent = self._parent(dest_path)
        has_parent = _is_real_directory(parent)
        declined = self._declined(
            original,
            transformed,
            dest_path,
            atomic=atomic,
            swaps=swaps,
            has_parent=has_parent,
        )
        if declined is not None:
            return declined
        self._count_entry()
        if not has_parent or self._current.entry_removed:
            self._makedirs(parent, transformed)
        return None

    def _declined(
        self,
        original: ArchiveMember,
        transformed: ArchiveMember,
        dest_path: Path,
        *,
        atomic: bool,
        swaps: bool = False,
        has_parent: bool = False,
    ) -> ExtractionResult | None:
        """Apply the OverwritePolicy at ``dest_path``: the result if it declines, else
        ``None``. A check that skips the member comes first, so it cannot remove an
        entry under ``OverwritePolicy.REPLACE``. A parent the caller holds as a
        non-directory is handled first, as an explicit directory entry there would be
        (``_make_room_for_parents``), unless ``has_parent`` says that the parent is
        known to be a real directory. That keeps the rule across both calls: the
        parent's own skip check runs before it removes anything, and once it has
        replaced the parent nothing is left at ``dest_path`` for
        ``_prepare_destination`` to skip."""
        if not (
            has_parent or self._make_room_for_parents(transformed, dest_path)
        ) or not self._prepare_destination(
            transformed, dest_path, atomic=atomic, swaps=swaps
        ):
            return ExtractionResult(
                original, None, ExtractionStatus.NOT_OVERWRITTEN, None
            )
        return None

    def _check_entry_room(self) -> None:
        """Under REPLACE, refuse the member past ``max_entries`` before it removes what
        is at its destination. The other policies remove nothing, and may still keep
        the member out, so for them the limit waits for ``_count_entry``."""
        if self._current.entry_due and self._overwrite is OverwritePolicy.REPLACE:
            self._state.tracker.check_entry_room()

    def _count_entry(self) -> None:
        """Count the member toward ``max_entries``, now that the overwrite policy has
        let it in, unless it was counted when it was staged."""
        current = self._current
        if current.entry_due:
            self._state.tracker.count_entry()
            current.entry_due = False
            current.entry_counted = True

    # --- collision resolution ------------------------------------------------------

    def _resolve_collision(
        self,
        original: ArchiveMember,
        transformed: ArchiveMember,
        requested: Path,
    ) -> tuple[Path, _Claim | None, Path | None]:
        """Resolve an O2 name collision, returning
        ``(dest_path, redirected_from, collided_with)``.

        ``redirected_from`` is the prior claim when this member was routed onto an
        already-written destination (so the caller can revise that member's result), and
        ``None`` otherwise — including under RENAME, which writes somewhere fresh.

        ``collided_with`` is the prior path whenever a collision *event* occurred, which
        is the wider set: RENAME collides and then avoids the destination, so it reports
        a path here while reporting no redirection. A collision event is a claim held by
        this run, outside TRUSTED. A pre-existing on-disk obstacle is not one, and
        reports ``None``.

        Directories are structural (parents recur, entries merge) and are never claimed
        in the map, so a directory member landing on a real directory merges into it.
        A non-directory member landing on a directory this run wrote or created as a
        parent still collides with it (``_run_directory_at``): ``collided_with`` and the
        abort apply, and the policy then meets the directory as it would any other.
        One landing on an entry that is not a real directory (a file or a symlink) goes
        through the same resolution as any other member: under every policy it collides
        with a claim this run holds there, so ``collided_with``, the abort and a REPLACE
        revision of the earlier member work as they do for files. Under RENAME it gets a
        ``name (N)`` too, as removing that entry would lose it, and the members inside it
        follow it there (``_follow_renamed_dirs``). For a tracked member whose key is
        already claimed THIS run, a collision is deterministic on every OS: route
        ERROR/SKIP/REPLACE to the prior path so the existing OverwritePolicy machinery
        handles it uniformly, or derive a fresh ``name (N)`` under RENAME. TRUSTED keys
        on the exact name and defers to the local OS (no collision *event*, but RENAME
        still uses the map to avoid re-deriving names). Hardlinks held for the second
        pass claim their name here too, at their place in archive order.

        Under RENAME, a parent of ``requested`` that the caller holds as a file or a
        symlink first moves ``requested`` under a derived name for that parent
        (``_rename_callers_parent``).
        """
        if self._overwrite is OverwritePolicy.RENAME:
            requested = self._rename_callers_parent(requested)
        if transformed.type == MemberType.DIRECTORY and not self._blocks_directory(
            requested
        ):
            return requested, None, None
        # The owner of the entry there now: the claim under the key when the entry
        # is its file, else the claim whose file it is, under any name the
        # filesystem gives that file (a case variant on a case-insensitive
        # filesystem, an 8.3 short name), else the claim under the key. Under TRUSTED
        # it raises no collision (``collided`` below), but a REPLACE landing over it
        # still retires its claim, and a partial file it kept loses its path; for
        # anything else there the key's answer serves, and costs no ``lstat``.
        placements = self._state.placements
        by_file = bool(placements) and (
            self._policy is not ExtractionPolicy.TRUSTED
            or self._overwrite is OverwritePolicy.REPLACE
            or self._on_error is OnError.KEEP_PARTIAL
        )
        occupied = self._occupied(requested) if by_file else None
        key = self._collision_key(requested)
        prior = placements.owner(requested, key, occupied=bool(occupied))
        self._current.owner = prior
        self._current.owner_by_key = prior is not None and prior.key == key
        collided = (
            prior.path
            if prior is not None and self._policy is not ExtractionPolicy.TRUSTED
            else None
        )
        if (
            collided is None
            and transformed.type != MemberType.DIRECTORY
            and self._policy is not ExtractionPolicy.TRUSTED
        ):
            collided = self._run_directory_at(requested)
        if collided is not None:
            self._check_collision_abort(original, collided, directory=prior is None)
        if self._overwrite is OverwritePolicy.RENAME:
            self._current.rename_base = requested
            if prior is not None or (
                occupied if occupied is not None else self._occupied(requested)
            ):
                is_dir = transformed.type == MemberType.DIRECTORY
                free = self._derive_free_name(requested, is_dir=is_dir)
                return free, None, collided
            return requested, None, None
        if prior is not None and collided is not None:
            return prior.physical, prior, collided
        # A directory of this run (``collided``, set) is met where it is, by name.
        return requested, None, collided

    def _run_directory_at(self, path: Path) -> Path | None:
        """The directory this run wrote or created as a parent at ``path``, under any
        spelling that reaches it (``_is_run_directory``), or ``None``.

        Returned as the directory member's result reports it when one wrote it, so a
        caller joins ``collided_with`` to that result by path; a directory the run
        only created as a parent has no result, and is returned as ``path``."""
        state = self._state
        # Every directory the run created on disk is in ``run_dirs``: a run that made
        # none under this key pays no ``lstat``. A directory that was already in
        # ``dest`` is not there, even when a DIRECTORY member of this run merged into
        # it and reports it: it is the caller's, so landing on it is no collision.
        if not state.run_dirs.get(self._physical_key(path)):
            return None
        try:
            st = os.lstat(long_path(path))
        except (OSError, ValueError):
            return None
        if not stat.S_ISDIR(st.st_mode) or not self._is_run_directory(path, st):
            return None
        # The key is casefolded, so on a case-sensitive filesystem it can also cover
        # another directory (``X/`` beside ``x/``): only the same directory counts.
        for index in reversed(state.written_dirs.get(self._collision_key(path), ())):
            written = state.results[index].path
            if written is None:
                continue
            if written == path:
                return written
            with contextlib.suppress(OSError, ValueError):
                if os.path.samestat(st, os.lstat(long_path(written))):
                    return written
        return path

    def _parent(self, path: Path) -> Path:
        """``path.parent``, the same object again for the same ``path``.

        Writing a member asks for its parent up to three times (``_callers_parent``,
        which a member at the top of the destination answers without it,
        ``_make_room`` and the temp file next to it). Each new parent object builds
        its parts, its string and its comparison key again: a few microseconds a
        member that one cached object pays once. ``Path`` is immutable, so the cache
        holds no state to go stale."""
        if path is not self._parent_of:
            self._parent_path = path.parent
            self._parent_of = path
        return cast("Path", self._parent_path)

    def _callers_parent(self, path: Path) -> Path | None:
        """The parent of ``path`` under the destination that the caller holds as an
        entry that is not a directory (a file, or a symlink that does not resolve to
        a directory), or ``None``. Only the nearest to the destination can exist: the
        directories below it are not there yet.

        The member implies that parent as a directory, and it meets OverwritePolicy as
        an explicit directory entry would (``_make_room_for_parents``). One the run
        wrote is not the caller's: ``_makedirs`` fails the member with an error that
        names it."""
        dest = self._state.dest
        spelled = os.fspath(path)
        if spelled == self._state.dest_prefix + os.path.basename(spelled):
            # A member at the top of the destination, compared as strings: a
            # ``Path`` comparison of a new parent costs a few times more.
            return None
        parent = self._parent(path)
        # ``parent == dest`` still catches what the string test cannot: a destination
        # equal under ``Path`` rules but spelled differently (case on Windows).
        if (
            parent in self._state.created_dirs
            or parent == dest
            or self._nearest_entry_is_directory(parent)
        ):
            # The common case: a directory this run made, else one stat for each
            # missing directory and one for the directory they go in.
            # ``created_dirs`` keeps one the run made and later removed: whatever
            # stands at that name now, the run put there, so it is not the caller's.
            return None
        try:
            parts = parent.relative_to(dest).parts
        except ValueError:
            return None
        probe = dest
        for part in parts:
            probe = probe / part
            try:
                st = os.lstat(long_path(probe))
            except (OSError, ValueError):
                return None
            if _leads_to_directory(probe, st):
                continue
            if probe in self._current.parked or not self._is_callers_entry(probe, st):
                return None
            return probe
        return None

    def _nearest_entry_is_directory(self, path: Path) -> bool:
        """Whether the nearest entry to ``path`` that is on disk, ``path`` itself or a
        parent of it under the destination, is a directory or a symlink to one. Then
        no parent of ``path`` is a non-directory: the lookup went through the ones
        above that entry, and the ones below it do not exist. ``False`` when it is
        anything else or cannot be looked at."""
        top = self._state.dest_as_parent
        directory = os.fspath(path)
        while directory != top:
            try:
                st = os.lstat(long_path(directory))
            except FileNotFoundError:
                head = os.path.dirname(directory)
                if head in ("", directory):
                    break
                directory = head
                continue
            except (OSError, ValueError):
                return False
            return _leads_to_directory(directory, st)
        # Nothing on the way exists: the destination does.
        return True

    def _rename_callers_parent(self, requested: Path) -> Path:
        """``requested`` moved under a derived name for its parent that the caller
        holds as a non-directory (``_callers_parent``), as RENAME writes an explicit
        directory entry there: ``foo/x`` -> ``foo (1)/x``. The later members inside
        it follow it (``_follow_renamed_dirs``), so the name is derived once."""
        blocked = self._callers_parent(requested)
        if blocked is None:
            return requested
        renamed_dirs = self._state.renamed_dirs
        renamed = renamed_dirs.get(blocked)
        if renamed is None:
            renamed = renamed_dirs[blocked] = self._derive_free_name(
                blocked, is_dir=True
            )
        return renamed / requested.relative_to(blocked)

    def _make_room_for_parents(self, member: ArchiveMember, path: Path) -> bool:
        """Apply OverwritePolicy to a parent of ``path`` that the caller holds as a
        non-directory (``_callers_parent``), as for an explicit directory entry
        there: ERROR raises, SKIP returns False, REPLACE removes the entry and returns
        True. RENAME moved ``path`` away from it already
        (``_rename_callers_parent``)."""
        blocked = self._callers_parent(path)
        if blocked is None:
            return True
        return self._prepare_destination(member, blocked)

    def _blocks_directory(self, path: Path) -> bool:
        """Whether ``path`` holds an entry that a directory member cannot merge into
        (``_merges_directory``): a file or a symlink (to a directory too, as it is never
        written through)."""
        if not self._occupied(path):
            return False
        try:
            st = os.lstat(long_path(path))
        except (OSError, ValueError):
            return False
        return not self._merges_directory(path, st)

    def _merges_directory(self, path: Path, st: os.stat_result) -> bool:
        """Whether a directory member at ``path`` merges into the entry there (``st``
        its ``lstat``): a real directory, or the destination root whatever it is. The
        root is decided by name, as it may be the caller's link to a directory: it is
        where the caller asked to extract, so a ``./`` member never replaces or
        renames it."""
        if is_link(path, st):
            return path == self._state.dest
        return stat.S_ISDIR(st.st_mode)

    def _follow_renamed_dirs(self, requested: Path, *, is_dir: bool) -> Path:
        """``requested`` moved under the derived name of the nearest directory RENAME
        wrote elsewhere (``dd/f`` -> ``dd (1)/f``), or unchanged when none contains it.

        Only a directory member also matches itself: a second ``dd/`` merges into
        ``dd (1)/`` as directories always merge, which a streaming pass needs because
        the first copy is still in place, superseded, when the second arrives. A file
        that only shares the renamed directory's name is not inside it, and resolves
        its own collision from the name it asked for (``dd (2)``, not ``dd (1) (1)``)."""
        renamed_dirs = self._state.renamed_dirs
        if not renamed_dirs:
            return requested
        candidates = (requested, *requested.parents) if is_dir else requested.parents
        for ancestor in candidates:
            renamed = renamed_dirs.get(ancestor)
            if renamed is not None:
                return renamed / requested.relative_to(ancestor)
        return requested

    # --- per-member failure handling -----------------------------------------------

    @contextlib.contextmanager
    def _handling(
        self,
        member: ArchiveMember,
        *,
        kind: str,
        record: Callable[[ArchiveyError | OSError, ExtractionResult], bool],
        cleanup: Callable[[], None] | None = None,
    ) -> Generator[None, None, None]:
        """Run the work on ``member`` in either pass, and deal with its failure.

        A per-member failure (``ArchiveyError`` or ``OSError``) is named as listed,
        typed (``_classify``) and handed to ``record`` with the result it gives
        ``member``, for the caller to record. The run then stops on it or logs it
        (``_stop_or_log``), unless ``record`` returns True: the caller stops on it
        later. The always-stop errors pass through. Whatever the outcome, ``cleanup``
        runs, and then the links the work may have moved are rechecked
        (``_recheck_links``). Unless the run is stopping on the failure, an error from
        the recheck ends the run; a stopping run ends on the member's error and drops
        the recheck's. A ``_handling`` is never entered inside another, so nothing
        catches that error.
        """
        current = self._current
        link_error: ArchiveyError | OSError | None = None
        try:
            yield
        except (AlwaysStopResourceLimitError, DiagnosticRaisedError):
            raise
        except (ArchiveyError, OSError) as exc:
            if from_source_callback(exc) or self._raised_by_progress(exc):
                # The caller's own exception (``on_source_read`` or ``on_progress``
                # raised it): a stop, never one member's failure.
                raise
            spelled_from = current.spelled_from
            if isinstance(exc, ArchiveyError) and spelled_from is not None:
                _report_stored_spelling(exc, disk_spelled(spelled_from), spelled_from)
            error, status = self._classify(exc, member.name)
            failed = ExtractionResult(
                member,
                None,
                status,
                error,
                requested_path=current.requested_path,
                collided_with=current.collided_with,
            )
            if not record(error, failed):
                self._stop_or_log(exc, error, status, kind=kind, name=member.name)
        finally:
            if cleanup is not None:
                cleanup()
            link_error = self._recheck_links()
            self._settle_orphans()
        if link_error is not None:
            raise link_error

    def _stops_on_failure(self) -> bool:
        """Whether ``OnError`` halts on a member failure.

        Exhaustive on purpose: an ``OnError`` member this does not name raises instead
        of being treated as ``CONTINUE``, which would swallow its failures.
        """
        if self._on_error is OnError.STOP:
            return True
        if self._on_error is OnError.CONTINUE or self._on_error is OnError.KEEP_PARTIAL:
            return False
        assert_never(self._on_error)

    def _keeps_partial(self, exc: BaseException) -> bool:
        """Whether a FILE write that failed with ``exc`` while copying its data keeps
        what it wrote (``OnError.KEEP_PARTIAL``).

        Only a member's own failure, which the run goes on past: damaged data, a check
        that fails at the end of the data, a write error. Never a refusal, a limit
        (a limit refuses the content, it does not find it damaged), a diagnostic that
        stops the run, the caller's own exception, an interrupt, or a dry run, which
        writes no bytes."""
        return (
            self._on_error is OnError.KEEP_PARTIAL
            and self._dry is None
            and isinstance(exc, (ArchiveyError, OSError))
            and not isinstance(
                exc, (FilterRejectionError, ResourceLimitError, DiagnosticRaisedError)
            )
            and not from_source_callback(exc)
            and not self._raised_by_progress(exc)
        )

    def _raised_by_progress(self, exc: BaseException) -> bool:
        """Whether ``exc`` is what the caller's ``on_progress`` last raised. The run
        stops on it, so the record is never read for a later member. Kept here, not
        on the exception, which may refuse new attributes."""
        return self._progress_error is exc

    def _kept_partial_failure(
        self, kept: _PartialKept, member: ArchiveMember
    ) -> ExtractionResult:
        """The ``FAILED`` result of ``member`` whose partial file ``kept`` left, with
        the error typed and named as ``_handling`` names a failure, and logged as
        ``_stop_or_log`` logs one the run goes on past."""
        exc = kept.error
        spelled_from = self._current.spelled_from
        if isinstance(exc, ArchiveyError) and spelled_from is not None:
            _report_stored_spelling(exc, disk_spelled(spelled_from), spelled_from)
        error, status = self._classify(exc, member.name)
        # ``KEEP_PARTIAL`` never stops on a failure, and a refusal keeps nothing, so
        # this is logged rather than passed to ``_stop_or_log``.
        assert status is ExtractionStatus.FAILED
        logger.warning(
            "Kept the partial file of %s %r at %r: %s",
            member.type.value,
            member.name,
            display_path(self._shown(kept.path)),
            error,
        )
        return ExtractionResult(member, kept.path, status, error)

    def _note_kept_partials(self, exc: BaseException) -> None:
        """Name on ``exc``, the error the run raises with no report, each partial file
        ``OnError.KEEP_PARTIAL`` kept before it, so a caller can find them."""
        kept = [
            r.path
            for r in self._state.results
            if r.status is ExtractionStatus.FAILED and r.path is not None
        ]
        if kept:
            exc.add_note(
                "Partial files kept for failed members: "
                + ", ".join(repr(display_path(self._shown(path))) for path in kept)
            )

    def _classify(
        self, exc: ArchiveyError | OSError, member_name: str
    ) -> tuple[ArchiveyError | OSError, ExtractionStatus]:
        """The error to record for a member's failed work, and its status.

        EILSEQ and ENAMETOOLONG (and their Windows codes) come from the archive's name,
        not the filesystem's state, so they become typed failures, as does Windows
        refusing a symlink for want of privilege: see ``_typed_os_error``.
        """
        # Typed first: whether a path was too long is read from the path the call took.
        error = _typed_os_error(exc, member_name)
        if isinstance(exc, OSError):
            # Before it is recorded or logged: a dry run's error names dest. The typed
            # error keeps ``exc`` as its cause, so this reaches that too.
            self._rebase_os_error(exc)
        if isinstance(error, FilterRejectionError):
            return error, ExtractionStatus.BLOCKED
        return error, ExtractionStatus.FAILED

    def _stop_or_log(
        self,
        exc: ArchiveyError | OSError,
        error: ArchiveyError | OSError,
        status: ExtractionStatus,
        *,
        kind: str,
        name: str,
    ) -> None:
        """Raise ``error`` (``exc`` as caught) if the run stops on it, else log it."""
        # OnError governs failures only. A BLOCKED stops the run only under the
        # fail-closed AbortOn.BLOCKED_MEMBER opt-in, under every OnError value; its
        # recorded result is discarded with the rest of the report.
        if (self._stops_on_failure() and status is ExtractionStatus.FAILED) or (
            status is ExtractionStatus.BLOCKED
            and AbortOn.BLOCKED_MEMBER in self._abort_on
        ):
            if error is exc:
                raise error
            raise error from exc
        # No diagnostic: the recorded result is the whole record of this outcome (the
        # placement clause in ``diagnostics``).
        # archivey/cli/logging_config.py matches this format string literally.
        logger.warning("Skipping %s %r: %s", kind, name, error)

    # --- collision claims and keys -------------------------------------------------

    def _check_collision_abort(
        self, original: ArchiveMember, collided: Path, *, directory: bool
    ) -> None:
        """Abort on a collision event with ``collided`` if the caller asked to be
        stopped by one. ``directory`` says that ``collided`` is a directory this run
        made (``_run_directory_at``), which no member may have written: one created
        only as a parent is at the name the aborting member asked for.

        Fires on **every** non-TRUSTED collision whatever resolution follows — replaced,
        skipped, errored or renamed — because the trigger is the collision itself, not its
        outcome. Without the opt-in a collision is not an error: OverwritePolicy resolves
        it and both members' results record what happened.
        """
        if AbortOn.NAME_COLLISION not in self._abort_on:
            return
        what = "a directory this run created at" if directory else "already-written"
        raise _AbortExtraction(
            NameCollisionError(
                f"Name collision with {what} {display_path(self._shown(collided))}",
                member_name=original.name,
            )
        )

    def _register_collision_key(
        self, transformed: ArchiveMember, result: ExtractionResult, result_index: int
    ) -> None:
        """Claim the key for an actually-written non-directory member so later members
        collide against it.

        The claim carries ``result_index`` so a later REPLACE onto this destination can
        revise this member's result to OVERWRITTEN. Re-claiming a key transfers it: after
        a replacement, a third member colliding revises the second, not the first."""
        if transformed.type != MemberType.DIRECTORY and _wrote_at_path(result):
            assert result.path is not None
            # A REPLACE landed over the owner's file, so its claim goes with it, under
            # whatever key it was made (``Placements.land``). Every other policy
            # writes only where no entry was, or under a fresh name.
            replaced = (
                self._current.owner
                if self._overwrite is OverwritePolicy.REPLACE
                else None
            )
            self._claim(result.path, result_index, replaced=replaced)

    def _rel_name(self, path: Path) -> str:
        """``path`` relative to the extraction root, as written, for messages."""
        return path.relative_to(self._state.dest).as_posix()

    def _claim(self, path: Path, index: int, *, replaced: _Claim | None = None) -> None:
        """Claim ``path`` for result ``index``, keyed on where it physically is now,
        over the file of ``replaced`` when one was there (``Placements.land``).

        The key is remembered per path, so releasing the claim later finds it even after
        a symlink in ``path`` was replaced and ``path`` resolves somewhere else."""
        self._state.placements.land(
            path,
            self._collision_key(path),
            self._physical_path(path),
            index,
            replaced=replaced,
        )

    def _claimed_key(self, path: Path) -> str:
        """The key ``path`` was claimed under, or its current key if it was not."""
        key = self._state.placements.claimed_key(path)
        return key if key is not None else self._collision_key(path)

    def _record_run_symlink(self, path: Path) -> None:
        """Record the symlink this run just created at ``path``
        (``_refuse_through_run_link``)."""
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return
        state = self._state
        if st.st_ino:
            state.run_symlinks[st.st_dev, st.st_ino] = self._physical_path(path)
        else:
            state.run_symlink_keys.add(self._physical_key(path))
        # Only a name that is on disk is cached (``_goes_through_run_link``), and a
        # new link's name held nothing, or what it held was removed first. A file's
        # name has no cached answer, and every other removal this run makes clears
        # the cache: a link it replaces or removes (``_note_link_change``), and a
        # directory it replaces, takes back or removes for an anti-item
        # (``_note_link_change``, ``_resolutions_changed``). What changes is the
        # answer for a caller's symlink whose resolution looked up this name: caller
        # ``c -> s/sub``, then the run's ``s -> e``.
        if state.links.caller_walk_moved(path):
            state.through_run_link.clear()
            state.links.forget_caller_walks()

    def _refuse_through_run_link(self, member: ArchiveMember, path: Path) -> None:
        """Refuse ``member`` when its path goes through a symlink this run created:
        ``s -> e``, then ``s/x``. Under every policy (maintainer decision,
        2026-11-17): none of 82,635 release tarballs in tar-minefield's
        ``tree.through-symlink`` scan does this, bsdtar refuses it too, and a member's
        path is then fixed by its name and the caller's destination, never by a link
        the archive made. A symlink the caller had in the destination is followed,
        unless its own resolution goes through a link of this run
        (``_is_run_symlink``)."""
        if not self._state.run_symlinks and not self._state.run_symlink_keys:
            return
        if self._goes_through_run_link(os.path.dirname(os.fspath(path))):
            raise FilterRejectionError(
                "Path goes through a symlink this extraction created",
                member_name=member.name,
            )

    def _goes_through_run_link(self, parent: str) -> bool:
        """Whether the directory ``parent`` (as spelled under the destination) is, or
        is under, a symlink this run created, or a caller's symlink that resolves
        through one (``_is_run_symlink``). A loop, not recursion: a name can be
        thousands of components deep.

        Cached per directory or link on disk, so each costs one ``lstat`` (and a
        caller's symlink one walk) until one is removed or replaced
        (``_resolutions_changed``), or a run link is made at a name a caller's
        symlink's walk looked up (``_record_run_symlink``). Any other name is not
        cached: a later member may make a link there."""
        state = self._state
        cache = state.through_run_link
        dest = os.fspath(state.dest)
        # The directories from ``parent`` up to the first one already known. The walk
        # stops at the destination, or above it. Compared with ``dest_prefix``, not
        # ``dest``: under ``dest="."`` a member's path is ``s/x``, whose top
        # directory ``s`` is as long as ``.``, and the prefix is ``""``.
        prefix_len = len(state.dest_prefix)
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
        if self._is_run_link_entry(path, st):
            return True
        return self._state.links.caller_link_reaches(
            path, lambda found, found_st: self._is_run_link_entry(Path(found), found_st)
        )

    def _is_run_link_entry(self, path: Path, st: os.stat_result) -> bool:
        """Whether the symlink at ``path``, ``lstat``-ed as ``st``, is one this run
        created. Decided by identity, not by spelling, so a case variant, a name
        Windows trims or an 8.3 short name that reaches the link is caught too. Where
        the filesystem reports inode 0, by ``_physical_key``, which folds case and
        trims a trailing dot or space.

        The run's link must still be where it was made. Once it was replaced or removed,
        another symlink can have its inode number: a dry run copies the caller's in as
        the members name them, and some filesystems (ext4) reuse a number at once."""
        if not st.st_ino:
            return self._physical_key(path) in self._state.run_symlink_keys
        identity = (st.st_dev, st.st_ino)
        made_at = self._state.run_symlinks.get(identity)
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

    def _physical_rel(self, path: Path) -> str | None:
        """Where ``path`` is, relative to the destination root and ``/``-separated, with
        its parent resolved; ``None`` when that parent does not resolve inside the root.

        It runs several times per member, so it works on strings and caches each
        parent's answer, and the last path's, until a symlink changes
        (``_resolutions_changed``)."""
        state = self._state
        if path is state.resolved_last[0]:
            return state.resolved_last[1]
        parent, name = os.path.split(os.fspath(path))
        resolved_parents = state.resolved_parents
        rel_parent = resolved_parents.get(parent)
        if rel_parent is None:
            rel_parent = self._extend_resolved_parent(parent)
        if rel_parent is None:
            rel_parent = self._resolve_parent(parent)
        if rel_parent is None:
            return None
        rel = rel_parent + name
        state.resolved_last = (path, rel)
        return rel

    def _resolve_parent(self, parent: str) -> str | None:
        """``_physical_rel``'s answer for the directory ``parent``, by the full
        resolution, cached when it is inside the root."""
        root = os.fspath(self._state.dest_root)
        try:
            resolved = os.fspath(resolve_or_raise_on_loop(Path(parent)))
        except OSError:
            return None
        prefix = root if root.endswith(os.sep) else root + os.sep
        if os.path.normcase(resolved) == os.path.normcase(root):
            rel_parent = ""
        elif os.path.normcase(resolved).startswith(os.path.normcase(prefix)):
            rel_parent = resolved[len(prefix) :].replace(os.sep, "/") + "/"
        else:
            return None
        self._state.resolved_parents[parent] = rel_parent
        return rel_parent

    def _extend_resolved_parent(self, parent: str) -> str | None:
        """``_physical_rel``'s answer for the directory ``parent`` from the nearest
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
        resolved_parents = self._state.resolved_parents
        top = self._state.dest_as_parent
        # ``parent`` and the directories above it with no answer yet, nearest first.
        unknown: list[tuple[str, str]] = []
        directory = parent
        while (rel := resolved_parents.get(directory)) is None:
            if directory == top:
                # The walk up ends at the destination at the latest. ``_fixed_dest``
                # keeps a member from moving it; it is still resolved here, once per
                # link change, so that no answer in the cache is an assumption.
                rel = self._resolve_parent(top)
                if rel is None:
                    return None
                break
            head, last = os.path.split(directory)
            if last in ("", ".", ".."):
                return None
            unknown.append((directory, last))
            directory = head
        root = os.fspath(self._state.dest_root)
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

    def _physical_path(self, path: Path) -> Path:
        """Where ``path`` is, under the destination as given, with its parent
        resolved (``_physical_rel``); ``path`` itself when that parent does not resolve
        inside the root."""
        rel = self._physical_rel(path)
        if rel is None:
            return path
        prefix = self._state.dest_prefix
        if os.fspath(path) == prefix + rel.replace("/", os.sep):
            # The common case, a parent that resolves to itself: ``path`` is already
            # that path, and a join would only build an equal one (a few microseconds).
            return path
        return self._state.dest / rel

    def _collision_key(self, path: Path) -> str:
        """The collision-map key of the entry at ``path``: where it physically is.

        The parent is resolved, so two members that reach one file by different names
        collide: ``s/f`` through the caller's ``s -> d`` is ``d/f``. The final
        component is not followed, as a member's own destination never is. A parent
        that does not resolve inside the destination (it was checked when the member
        was accepted, so only a later change can do that) falls back to the name as
        written.
        """
        rel = self._physical_rel(path)
        if rel is None:
            rel = self._rel_name(path)
        return collision_key(rel, self._policy)

    def _physical_key(self, path: Path) -> str:
        """The key of the directory at ``path`` in ``run_dirs`` and ``pending_dirs``:
        where it physically is, with case and Unicode normalization folded and a trailing
        dot or space trimmed under every policy.

        ``_collision_key`` folds only under ``STRICT`` and ``STANDARD``, because it
        decides which member's result a name reaches. These two maps ask whether a
        directory is one this run made, which does not depend on how the archive spelled
        it: on a case-insensitive filesystem ``D/`` and ``d/`` are one directory under
        ``TRUSTED`` too, as ``d.`` and ``d`` are on Windows. Where the folded key covers
        two directories (``X/`` beside ``x/`` on a case-sensitive filesystem), the readers
        tell them apart on disk.
        """
        rel = self._physical_rel(path)
        if rel is None:
            rel = self._rel_name(path)
        return collision_key(rel, ExtractionPolicy.STANDARD)

    def _derive_free_name(self, requested: Path, *, is_dir: bool) -> Path:
        """The first ``name (N)`` (N = 1, 2, …) free both in the collision map and on disk.

        :func:`~archivey.paths.numbered_name` spells each candidate (``photo.jpg`` →
        ``photo (1).jpg``), the same spelling the CLI's single-root hoist uses.

        The search resumes after the last ``N`` this run handed out for the same
        collision key, rather than starting at 1 each time: restarting made ``k``
        members colliding on one key cost ``k²`` probes, which a hostile archive of
        case-variant names turns into hours. The counter records names handed out, not
        names taken, so a member renamed and then failing to write leaves a gap in the
        numbering (``(1)`` unused, next member gets ``(2)``). The result is still
        deterministic, which is what the spec asks. ``_release_claim`` resets the
        counters, so a name freed by an anti-item is found again."""
        parent = requested.parent
        rename_next = self._state.rename_next
        counter_key = self._collision_key(requested)
        n = rename_next.get(counter_key, 1)
        dry = self._dry
        while True:
            candidate = parent / numbered_name(requested.name, n, is_dir=is_dir)
            candidate_key = self._collision_key(candidate)
            if self._state.placements.at_key(candidate_key) is None:
                if dry is not None:
                    # The probe meets what dest holds at this exact name.
                    dry.bring_in_candidate(candidate)
                if not self._occupied(candidate):
                    rename_next[counter_key] = n + 1
                    return candidate
            n += 1

    def _apply_anti_item(
        self, original: ArchiveMember, dest_path: Path
    ) -> ExtractionResult:
        """Delete what an earlier member of this run wrote at the anti-item's name.

        An exact path this run wrote wins. Otherwise the name is looked up through the
        collision map, so it matches the way every other collision does: under STRICT
        and STANDARD, an anti-item ``readme`` deletes the ``README`` this run wrote,
        which on a case-insensitive filesystem is the file it names. TRUSTED keys on the
        exact name, so there the name decides as the platform compares paths: on Windows
        ``readme`` is the ``README`` this run wrote, and its claim is found by the file
        (``Placements.owner``). Directories are not in the map, so a directory matches
        only by its exact path. Nothing is deleted that this run did not write.
        """
        written_paths = self._state.written_paths
        placements = self._state.placements
        key = self._collision_key(dest_path)
        claim = placements.at_key(key)
        if claim is None and dest_path in written_paths and self._occupied(dest_path):
            # A name the key does not fold that still reaches a written file: under
            # TRUSTED on Windows, ``readme`` is the ``README`` this run claimed.
            claim = placements.owner(dest_path, key, occupied=True)
        # The claim's own spelling is the one the run wrote and claimed: on Windows
        # ``readme`` is in ``written_paths`` when ``README`` is (``WindowsPath``
        # equality folds case), and the claim is released by its spelling.
        if (
            claim is not None
            and claim.path in written_paths
            and (dest_path not in written_paths or claim.path == dest_path)
        ):
            dest_path = claim.path
        if dest_path not in written_paths:
            return ExtractionResult(
                original, dest_path, ExtractionStatus.EXTRACTED, None
            )
        try:
            st = os.lstat(long_path(dest_path))
        except FileNotFoundError:
            written_paths.discard(dest_path)
            self._release_claim(dest_path)
            return ExtractionResult(
                original, dest_path, ExtractionStatus.EXTRACTED, None
            )
        with self._readonly_cleared(dest_path):
            if stat.S_ISDIR(st.st_mode):
                os.rmdir(long_path(dest_path))
                # Its member's metadata has no directory left to go on.
                self._drop_pending_dir(dest_path)
                # The groups whose entry it held lose it with it.
                self._settle_removed_directory(st, groups_only=True)
                # A later link may take the name (``_record_run_symlink``).
                self._resolutions_changed()
            else:
                os.unlink(long_path(dest_path))
            if stat.S_ISLNK(st.st_mode):
                self._note_link_change(dest_path)
        written_paths.discard(dest_path)
        self._release_claim(dest_path)
        self._forget_source_path(dest_path)
        return ExtractionResult(original, dest_path, ExtractionStatus.EXTRACTED, None)

    def _release_claim(self, path: Path) -> None:
        """Drop the collision claim on ``path`` once its content is gone.

        ``written_paths`` and the claims both track what this run put on disk, so
        an anti-item delete has to clear both or the map keeps advertising a claim for
        content that no longer exists — which a later same-key member would see as a
        collision, aborting under ``AbortOn.NAME_COLLISION`` against an empty destination
        or revising an already-deleted member to ``OVERWRITTEN``."""
        if self._state.placements.release(path, self._claimed_key(path)):
            # A freed name can be the first free one for a later RENAME again.
            self._state.rename_next.clear()

    # --- FILE, SYMLINK and HARDLINK writers ----------------------------------------

    def _write_file(
        self,
        original: ArchiveMember,
        transformed: ArchiveMember,
        stream: BinaryIO | None,
        dest_path: Path,
    ) -> ExtractionResult:
        """Write a FILE member at ``dest_path`` atomically (``_write_file_atomic``),
        and record the path as a source for later hardlinks to it.

        The bytes come from one of three places: the member's data read again, for a
        member that was yielded as a link and turned out a file; the file this run
        wrote for a RAR file copy's source (``_open_written_source``); or else
        ``stream``, or the staged file of a pass that stages its members.

        Under ``OnError.KEEP_PARTIAL``, a copy that fails part-way returns a ``FAILED``
        result whose ``path`` is the partial file kept (``_PartialKept``); every
        other failure raises.
        """
        state = self._state
        declined = self._make_room(original, transformed, dest_path, atomic=True)
        if declined is not None:
            return declined
        try:
            dest_path = self._write_file_data(original, transformed, stream, dest_path)
        except _PartialKept as kept:
            # Not recorded as a source for hard links or file copies: its content is
            # not the member's.
            return self._kept_partial_failure(kept, original)
        if self._dry is None and id(original) in state.declined:
            # A file that cannot be looked at now is simply not copied from.
            with contextlib.suppress(OSError):
                state.written_files[original.member_id, dest_path] = _file_identity(
                    os.stat(long_path(dest_path), follow_symlinks=False)
                )

        # Record this FILE's path under the ORIGINAL member id so later hardlinks whose
        # link_target_member is this member can os.link against it.
        self._record_source_path(original.member_id, dest_path)
        return ExtractionResult(
            original,
            dest_path,
            ExtractionStatus.EXTRACTED,
            None,
            requested_path=self._current.requested_path,
        )

    def _write_file_data(
        self,
        original: ArchiveMember,
        transformed: ArchiveMember,
        stream: BinaryIO | None,
        dest_path: Path,
    ) -> Path:
        """Write a FILE member's bytes at ``dest_path`` for ``_write_file``, from where
        it says, and return the name the file landed on. Raises ``_PartialKept`` when
        ``OnError.KEEP_PARTIAL`` kept a partial file."""
        state = self._state
        staged = self._current.staged
        if stream is None and staged is None and self._current.retyped:
            # The pass yielded this member as a link, with no data stream, before its
            # data showed it is a file. Random access opens it now. A forward-only pass
            # is already past that data, so the content is out of reach: fail the member
            # rather than write an empty file for one the archive carries in full.
            reader = state.reader
            if reader._streaming:
                raise ExtractionError(
                    f"{quoted(original.name)} is flagged as a link but its data is a "
                    "file's content, which a streaming pass cannot go back for",
                    member_name=original.name,
                )
            reopened = reader._lazy_member_stream(original)
            try:
                return self._write_file_atomic(
                    reopened, dest_path, transformed, keep_partial=True
                )
            finally:
                # This run's own stream, so not ``close()``: that refuses inside a
                # callback, and the caller may run this extraction in one.
                reopened._close_owned()
        written_source = self._open_written_source(original, dest_path)
        if written_source is not None:
            # A file copy whose source this run wrote: its bytes come from that file,
            # and ``stream`` is closed unread, so nothing decodes the source again.
            # Read with no digest check, because none is needed: the source's write
            # read its stream to the end through the source's digest and size checks,
            # and a write that failed them recorded no identity to copy from.
            with written_source:
                return self._write_file_atomic(
                    written_source, dest_path, transformed, keep_partial=True
                )
        state.streaming_now = id(original) if stream is not None else None
        try:
            return self._write_file_atomic(
                stream, dest_path, transformed, staged=staged, keep_partial=True
            )
        finally:
            state.streaming_now = None

    def _keep_copy_source(self, source: ArchiveMember) -> bool:
        """Whether the pass keeps a RAR file copy's source for its copies.

        Asked when the source's first byte is decoded. Not when this run is writing the
        source from its stream: the copies then come from the file written
        (``_open_written_source``). A dry run writes empty files, so it keeps every
        source.
        """
        if self._dry is not None or id(source) != self._state.streaming_now:
            return True
        self._state.declined.add(id(source))
        return False

    def _open_written_source(
        self, original: ArchiveMember, dest_path: Path
    ) -> BinaryIO | None:
        """The file this run wrote for a RAR file copy's source, opened, or ``None``.

        ``None`` when ``original`` is not a file copy, its source was not written (a
        selector or filter dropped it, its write failed, or a later member of its name
        took its place), its sizes disagree, or the file no longer is the one written:
        another inode, size or modification time than ``written_files`` recorded for
        the source's own write (a later member written to the same path does not
        count). The check is made on the opened file, so a swap between check and read
        is caught too. The caller then reads the copy's own stream, which serves the source's
        bytes from the pass or decodes them again.
        """
        source = original.link_target_member
        if (
            self._dry is not None
            or source is None
            or not original.extra.get(EXTRA_IS_FILE_COPY)
            or source.size != original.size
        ):
            return None
        for path in self._state.source_paths.get(source.member_id, ()):
            expected = self._state.written_files.get((source.member_id, path))
            # Never the copy's own destination: the atomic write would replace the
            # file it is reading.
            if expected is None or path == dest_path:
                continue
            try:
                f = open(long_path(path), "rb")  # noqa: SIM115 - returned open
            except OSError:
                continue
            try:
                found = _file_identity(os.fstat(f.fileno()))
            except OSError:
                found = None
            if found is not None and found == expected and found[2] == original.size:
                return f
            f.close()
        return None

    def _write_symlink(
        self,
        original: ArchiveMember,
        transformed: ArchiveMember,
        dest_path: Path,
    ) -> ExtractionResult:
        """Create the symlink ``transformed`` at ``dest_path``, then resolve it on disk
        and remove it again if it leads out of the destination.

        A link the archive records no target for is ``LINK_TARGET_UNAVAILABLE``; one
        whose recorded target could not be read fails.
        """
        target = transformed.link_target
        if target is None and original.link_target_unrecorded:
            # The archive says this is a link and records nowhere for it to point — a
            # 7-Zip-written directory symlink or junction, or a reparse buffer naming
            # nothing. There is nothing to write, and nothing here went wrong, so this
            # is a LINK_TARGET_UNAVAILABLE result rather than a per-member failure that
            # OnError.STOP would turn into an aborted extraction.
            # Checked before _make_room so a member we are not going to
            # write cannot unlink an existing destination under OverwritePolicy.REPLACE.
            return ExtractionResult(
                original, None, ExtractionStatus.LINK_TARGET_UNAVAILABLE, None
            )

        if target is None:
            # Unset for any other reason, which always means the archive records a
            # target this read could not produce. A data-stored target has been looked
            # for by now, either while listing or by `_transform` on request, so it is
            # out of reach: compressed, split across volumes, encrypted, or refused as
            # too long. The status above would claim success while dropping a member
            # the archive describes in full, so this is a per-member failure. The
            # reason is the backend's to report:
            # `BaseArchiveReader._emit_link_target_unavailable`.
            raise LinkTargetNotFoundError(
                "Symlink has no target",
                reason=LinkTargetNotFoundReason.UNREADABLE,
                member_name=transformed.name,
            )

        declined = self._make_room(
            original, transformed, dest_path, atomic=False, swaps=True
        )
        if declined is not None:
            return declined
        # A symlink is target-independent: create it even if the target was filtered out,
        # appears later, or lies outside the archive — it may dangle. Only the escape
        # check below constrains it. An os.symlink failure (unsupported FS) propagates as
        # a per-member OnError failure; no copy-the-target fallback. A dry run creates
        # an absolute target that names dest pointing into its scratch copy instead.
        on_disk = self._link_target_on_disk(target)
        checked = not self._keeps_rooted_target(target)
        replaced_link: tuple[str, bool] | None = None
        prior_kind = self._state.link_kinds.get(dest_path)
        if self._current.old_entry is _OldEntry.KEPT:
            # A file or symlink is there for the link to replace. It stays until the
            # link is checked and made, so a link refused here, or one the process
            # may not create (Windows without Developer Mode), leaves it.
            if checked:
                problem = _symlink_problem(
                    dest_path, on_disk, self._state.dest_root, replacing=True
                )
                if problem is not None:
                    raise FilterRejectionError(
                        problem, member_name=transformed.name, link_target=target
                    )
            replaced_link = self._symlink_at(dest_path)
            self._swap_link_into_place(
                dest_path,
                target,
                on_disk,
                by_rename=replaced_link is not None and replaced_link[1],
            )
        else:
            try:
                if _DIRECTORY_LINKS:
                    is_dir = self._link_to_directory(dest_path, target, on_disk)
                    os.symlink(
                        on_disk, long_path(dest_path), target_is_directory=is_dir
                    )
                    self._state.link_kinds[dest_path] = (on_disk, is_dir)
                else:
                    os.symlink(on_disk, long_path(dest_path))
            except FileExistsError as exc:
                # The name was taken after the existence check, as for a FILE or
                # HARDLINK landing (``_swap_into_place``).
                if not self._taken_after_check(dest_path, atomic=False):
                    raise
                raise self._refusal(dest_path, transformed) from exc
        self._resolutions_changed(created=True)

        # Resolve the link now that it exists, through the real filesystem, and remove
        # it if it escapes. check_universal checked the target against the tree as it
        # was; an earlier member's symlink on the target's path can still lead out
        # (`sub -> /tmp/evil`, then `sub/link -> x`). This cannot move before
        # os.symlink: until the link exists there is nothing to resolve, and resolving
        # the bare target string only repeats check_universal. A link that cannot be
        # resolved, a loop included on every Python version, counts as an escape: fail
        # safe rather than crash. This is the third layer of the `safe-extraction`
        # spec's "Symlink Escape Re-Validated at Extraction Time".
        # A later member can still change what this link resolves to; the caller
        # records the link in ``links`` for that.
        # Under TRUSTED a target from the filesystem root is written as stored and
        # may lead out (``is_rooted_link_target``); the parent check keeps every write
        # through it inside the destination.
        # A link that replaced an entry was checked before it did, so this finds a
        # problem there only on Windows, where that check cannot follow every walk
        # (``_symlink_problem``); a symlink it replaced is then put back.
        problem = (
            _symlink_problem(dest_path, on_disk, self._state.dest_root)
            if checked
            else None
        )
        if problem is not None:
            refusal = FilterRejectionError(
                problem,
                member_name=transformed.name,
                link_target=target,
            )
            try:
                os.unlink(long_path(dest_path))
            except OSError as exc:
                # The escaping link is still on disk. The member is still BLOCKED,
                # and its handler then ends the run with this error.
                self._rebase_os_error(exc)
                refusal.add_note(
                    "The symlink could not be removed and is still on disk: "
                    + exception_detail(exc, with_type=True)
                )
                self._state.unremoved_links.append(exc)
            else:
                if replaced_link is not None:
                    self._put_back_symlink(dest_path, replaced_link, prior_kind)
            self._resolutions_changed()
            raise refusal

        return ExtractionResult(original, dest_path, ExtractionStatus.EXTRACTED, None)

    def _symlink_at(self, path: Path) -> tuple[str, bool] | None:
        """The target of the symlink or junction at ``path`` and whether it is a
        Windows directory link, or ``None`` when ``path`` holds no link that can be
        read."""
        try:
            st = os.lstat(long_path(path))
            if not is_link(path, st):
                return None
            return os.readlink(long_path(path)), _is_windows_directory_link(path, st)
        except OSError:
            return None

    def _put_back_symlink(
        self,
        path: Path,
        link: tuple[str, bool],
        prior_kind: tuple[str, bool] | None,
    ) -> None:
        """Make again at ``path`` the symlink ``link`` (``_symlink_at``) that a link
        refused once it had landed replaced: on Windows the check before landing
        cannot follow every walk (``_symlink_problem``). The process has just made a
        symlink, so it may make this one; a junction comes back as a directory symlink
        with the same target. Made at ``path``'s spelling, which on a
        case-insensitive disk may differ from the one it had. Put back, the entry is
        as it was (``KEPT``), and the earlier member that wrote it keeps its result;
        a failure leaves it gone, as before."""
        target, is_dir = link
        try:
            os.symlink(target, long_path(path), target_is_directory=is_dir)
        except OSError as exc:
            self._rebase_os_error(exc)
            logger.warning(
                "Could not put back symlink %r: %s", str(self._shown(path)), exc
            )
            return
        self._current.old_entry = _OldEntry.KEPT
        if prior_kind is None:
            self._state.link_kinds.pop(path, None)
        else:
            self._state.link_kinds[path] = prior_kind

    def _swap_link_into_place(
        self, dest_path: Path, target: str, on_disk: str, *, by_rename: bool
    ) -> None:
        """Make the symlink to ``on_disk`` under a temporary name next to ``dest_path``,
        then move it over the file or symlink there, as a FILE lands
        (``_swap_into_place``). An ``os.symlink`` that fails, as it does on Windows
        without the privilege, fails before the entry is touched.

        POSIX ``rename(2)`` replaces the entry in one step. Windows will not move a
        directory link over a name, nor anything over a directory link
        (``by_rename``, the entry is one), so there the entry is removed first; the
        link is already made by then."""
        tmp = self._temp_sibling(self._parent(dest_path))
        is_dir = False
        if _DIRECTORY_LINKS:
            is_dir = self._link_to_directory(dest_path, target, on_disk)
            os.symlink(on_disk, long_path(tmp), target_is_directory=is_dir)
        else:
            os.symlink(on_disk, long_path(tmp))
        try:
            with self._readonly_cleared(dest_path):
                if is_dir or by_rename:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(long_path(dest_path))
                    self._old_entry_gone(dest_path, _OldEntry.REMOVED)
                    os.rename(long_path(tmp), long_path(dest_path))
                else:
                    os.replace(long_path(tmp), long_path(dest_path))
                    self._old_entry_gone(dest_path, _OldEntry.REPLACED)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(long_path(tmp))
            raise
        if _DIRECTORY_LINKS:
            self._state.link_kinds[dest_path] = (on_disk, is_dir)

    def _link_to_directory(self, dest_path: Path, target: str, on_disk: str) -> bool:
        """Whether the symlink at ``dest_path`` is made a directory link, where the
        platform has two kinds (``_DIRECTORY_LINKS``).

        Yes when its target is a directory now, or when the archive's listing shows
        the target is one (``_listed_directory``). A target the run has not written
        yet and the listing cannot place, as in a streaming pass, gets a file link;
        ``_settle_link_kinds`` remakes it once the run is done if it turned out a
        directory.
        """
        if os.path.isdir(long_path(os.path.join(dest_path.parent, on_disk))):
            return True
        return self._listed_directory(dest_path, target)

    def _listed_directory(self, dest_path: Path, target: str) -> bool:
        """Whether the archive's listing shows the target of a symlink at ``dest_path``
        is a directory: a directory member, or a name other members are inside.

        Matched by name, lexically from the link's place under the destination, and
        casefolded, as Windows matches names; on Windows a trailing dot or space is
        dropped from each listed name, as from the target. A target that leaves the
        destination, or is absolute, is not placed. A name the policy or a filter writes
        elsewhere is missed and left to ``_settle_link_kinds``.
        """
        state = self._state
        if state.listed is None:
            return False
        if state.listed_names is None:
            # One string per member: an ancestor is found by a prefix search, so no
            # string is built for each directory a deep name passes through.
            names: list[str] = []
            dirs: set[str] = set()
            for member in state.listed:
                # Trimmed on Windows as ``disk_spelled`` trims the target.
                name = posixpath.normpath(
                    trimmed_on_windows(member.name).replace("\\", "/").strip("/")
                )
                folded = name.casefold()
                names.append(folded)
                if member.type == MemberType.DIRECTORY:
                    dirs.add(folded)
            names.sort()
            state.listed_names = (names, dirs)
        try:
            rel_parent = dest_path.parent.relative_to(state.dest).as_posix()
        except ValueError:
            return False
        spelled = target.replace("\\", "/")
        if spelled.startswith("/"):
            return False
        named = posixpath.normpath(posixpath.join(rel_parent, spelled))
        if named == ".." or named.startswith("../"):
            return False
        folded = named.casefold()
        names, dirs = state.listed_names
        if folded in dirs:
            return True
        inside = folded + "/"
        at = bisect.bisect_left(names, inside)
        return at < len(names) and names[at].startswith(inside)

    def _settle_link_kinds(self) -> None:
        """Remake each symlink this run made of the wrong kind for what its target is
        now: a file link to a directory, or a directory link to anything else. Where
        the platform has one kind (POSIX), there is nothing to do.

        Only a link still at its path with the target it was made with is remade, so
        nothing a later member put there is touched. The new link is made under a
        temporary name and renamed into place. A failure is logged and leaves the
        link as it was, as metadata is best-effort.
        """
        state = self._state
        kinds, state.link_kinds = state.link_kinds, {}
        for path, (on_disk, is_dir) in kinds.items():
            if path not in state.written_paths:
                continue
            try:
                # Windows hands back an absolute target with the extended
                # prefix: compared plain, as it was created.
                if plain(os.readlink(long_path(path))) != on_disk:
                    continue
            except OSError:
                continue
            wanted = os.path.isdir(long_path(os.path.join(path.parent, on_disk)))
            if wanted == is_dir:
                continue
            tmp = self._temp_sibling(path.parent)
            try:
                os.symlink(on_disk, long_path(tmp), target_is_directory=wanted)
            except OSError as exc:
                self._rebase_os_error(exc)
                logger.warning(
                    "Could not remake symlink %r for its target: %s",
                    str(self._shown(path)),
                    exc,
                )
                continue
            try:
                # Not os.replace: Windows will not replace a directory link by name.
                os.unlink(long_path(path))
                try:
                    os.rename(long_path(tmp), long_path(path))
                except OSError:
                    # Put the link back as it was.
                    with contextlib.suppress(OSError):
                        os.symlink(on_disk, long_path(path), target_is_directory=is_dir)
                    raise
            except OSError as exc:
                self._rebase_os_error(exc)
                logger.warning(
                    "Could not remake symlink %r for its target: %s",
                    str(self._shown(path)),
                    exc,
                )
                with contextlib.suppress(OSError):
                    os.unlink(long_path(tmp))

    def _write_hardlink(
        self,
        original: ArchiveMember,
        transformed: ArchiveMember,
        dest_path: Path,
        result_index: int,
    ) -> ExtractionResult:
        """Create the hardlink ``transformed`` at ``dest_path`` against a path this run
        wrote its source's content to (``_place_link``).

        A source not on disk fails the link on a forward-only stream. On a re-readable
        one the link is made as an empty placeholder file, which the second pass fills
        (``_fill_held_sources``); a source that then fails fails the link.
        """
        source = original.link_target_member
        if source is None and original.link_target_unrecorded:
            # A hard link stored with an empty target names no member. GNU tar
            # substitutes "." and fails that one link; like a symlink with no target,
            # it is LINK_TARGET_UNAVAILABLE, reported at listing, not a failure that
            # OnError.STOP would turn into an aborted extraction.
            return ExtractionResult(
                original, None, ExtractionStatus.LINK_TARGET_UNAVAILABLE, None
            )
        if source is None:
            raise LinkTargetNotFoundError(
                "Hardlink target not found",
                reason=LinkTargetNotFoundReason.UNRESOLVED,
                member_name=transformed.name,
                link_target=original.link_target,
            )
        if source.type is not MemberType.FILE:
            # `link_target_member` is the end of the link chain, so anything but a
            # file here (a directory, a device) cannot share an inode. A hard link to
            # a symlink whose target is known never gets here: `_as_written` writes it
            # as a symlink. Only a FILE source is recorded in `source_paths`, so the
            # branches below would report this source as excluded.
            reason = (
                "a directory, and a hard link to a directory cannot be created"
                if source.type is MemberType.DIRECTORY
                else f"a {source.type.value}, not a regular file"
            )
            raise ExtractionError(
                f"Hardlink target {quoted(source.name)} is {reason}",
                member_name=transformed.name,
                link_target=source.name,
            )

        state = self._state
        if source.member_id not in state.source_paths and state.reader._streaming:
            # A streaming pass that meets a later copy of a name parks the earlier
            # copy until the later one is handled (``_park_earlier_copies``). A link
            # to that earlier copy (``file c``, then ``hard c -> c``) finds its
            # content there, as random access finds it in the archive.
            parked = self._parked_copy_of(source.member_id)
            if parked is not None:
                self._record_source_path(source.member_id, parked)
        self._drop_replaced_source_paths(source.member_id)
        if source.member_id in state.source_paths:
            declined = self._make_room(original, transformed, dest_path, atomic=True)
            if declined is not None:
                return declined
            dest_path = self._place_link(source.member_id, dest_path, transformed)
            if source.member_id in state.held:
                # A second name of a placeholder (or of a copy of one, past the
                # link-count limit or across devices): the second pass fills it too.
                self._hold(source, result_index, original, transformed, dest_path)
            return ExtractionResult(
                original, dest_path, ExtractionStatus.EXTRACTED, None
            )

        # Source not on disk: excluded by the selector or filter, or selected and
        # not written (a failure, SKIP, a later member that replaced it). A hard
        # link only names an earlier member, so it will not be written later.
        if state.reader._streaming:
            # Forward-only: the source's bytes already streamed past — unrecoverable. Per
            # spec this is a per-member ExtractionError handled by OnError. The policy
            # meets the name first, as for any member, so a link that random access
            # would skip or refuse at a taken name is skipped or refused here too.
            # REPLACE is left out: it could remove a directory there before the link
            # fails, and the result is FAILED either way. The link writes nothing, so
            # it is no entry for ``max_entries`` and gets no parents.
            if self._overwrite is not OverwritePolicy.REPLACE:
                declined = self._declined(original, transformed, dest_path, atomic=True)
                if declined is not None:
                    return declined
            raise ExtractionError(
                "Hardlink source was excluded or replaced by a later member, and "
                "cannot be recovered on a forward-only stream",
                link_target=source.name,
                member_name=transformed.name,
            )
        # Re-readable: the link is made here, at its place in archive order, as an
        # empty file (a placeholder), and the second pass puts the source's bytes in
        # it (``_fill_held_sources``). A made hard link is a regular file at its name
        # too, so every later member meets the placeholder as it would meet the made
        # link, under every overwrite policy: the filesystem answers, so nothing has
        # to model the link (GNU tar makes its delayed links the same way).
        declined = self._make_room(original, transformed, dest_path, atomic=True)
        if declined is not None:
            return declined
        dest_path = self._write_placeholder(dest_path, transformed)
        # The second pass decodes the source again and counts its bytes then.
        state.superseded_bytes.pop(source.member_id, None)
        self._record_source_path(source.member_id, dest_path)
        self._hold(source, result_index, original, transformed, dest_path)
        return ExtractionResult(original, dest_path, ExtractionStatus.EXTRACTED, None)

    def _write_placeholder(self, dest_path: Path, member: ArchiveMember) -> Path:
        """Land an empty, private file at ``dest_path`` as a held link's placeholder
        (``_write_hardlink``), as a FILE lands (``_swap_into_place``), and return the
        name it landed on. The second pass replaces it with a file that carries the
        link's metadata, so none is applied here."""
        fd, tmp = self._new_temp_file(self._parent(dest_path))
        os.close(fd)
        try:
            return self._swap_into_place(tmp, dest_path, member, fresh=True)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(long_path(tmp))
            raise

    def _parked_copy_of(self, source_id: int) -> Path | None:
        """The parked earlier copy of the current name that holds ``source_id``'s
        content (``_take_back_written`` forgot it as a source), or ``None``."""
        forgotten = self._state.forgotten_source
        for path in self._current.parked:
            if forgotten.get(path) == source_id and _is_regular_file(path):
                return path
        return None

    def _hold(
        self,
        source: ArchiveMember,
        result_index: int,
        original: ArchiveMember,
        transformed: ArchiveMember,
        landed: Path,
    ) -> None:
        """Record ``landed`` as one name of ``source``'s placeholder, for the second
        pass to fill (``_fill_held_sources``): where it physically is, and the file it
        names, so a later member that replaces a caller's symlink on its way, or the
        placeholder itself, does not make the second pass write elsewhere."""
        physical = self._physical_path(landed)
        try:
            st = os.lstat(long_path(physical))
        except OSError:
            # The file was landed a moment ago, so this is rare. The link fails
            # (``_handling``): the empty file it landed is removed and no longer
            # offered as the source's path, so no empty file stands for it and no
            # later link is made to it unfilled.
            self._forget_source_path(landed)
            with contextlib.suppress(OSError):
                os.unlink(long_path(physical))
            self._state.written_paths.discard(landed)
            raise
        held = self._state.held.setdefault(source.member_id, _HeldSource(source))
        link = _HeldLink(
            result_index,
            source.member_id,
            original,
            transformed,
            landed,
            physical,
            (st.st_dev, st.st_ino),
            spelled_from=self._current.spelled_from,
        )
        held.links.append(link)
        self._state.placeholder_at[landed] = link

    def _holds_placeholder(self, link: _HeldLink) -> bool:
        """Whether ``link``'s name still holds the placeholder it was made as: a later
        member has not replaced it, nor taken it back. Both checks are needed. Every
        replacement forgets the name as a source (``_forget_source_path``), which
        ends ``live``, but a member spelled through a caller's symlink that a later
        member replaced does not name it. The identity alone can match a new file that
        reused the inode of a placeholder removed since; that file is then not
        empty, unless its content is."""
        return link.live and self._is_placeholder_file(link)

    @staticmethod
    def _is_placeholder_file(link: _HeldLink) -> bool:
        """Whether ``link.physical`` is the empty file made as ``link``'s placeholder."""
        try:
            st = os.lstat(long_path(link.physical))
        except OSError:
            return False
        return (
            stat.S_ISREG(st.st_mode)
            and (st.st_dev, st.st_ino) == link.identity
            and st.st_size == 0
        )

    def _fill_held_sources(self, reader: BaseArchiveReader) -> None:
        """The second pass: read each held source once and put its bytes in every
        placeholder name of it that is still there, in archive order of the sources.

        The first pass made each such link as an empty file at its place in archive
        order (``_write_hardlink``), so every later member met it as it meets a made
        link, and nothing here changes a result except to fail a link. A placeholder
        a later member replaced holds nothing to fill. A placeholder this pass cannot
        fill is removed, so no empty file stands for a link that failed
        (``_remove_placeholders``, also on the way out of a stopped run)."""
        state = self._state
        needed = {
            source_id: held
            for source_id, held in state.held.items()
            if any(self._holds_placeholder(link) for link in held.links)
        }
        if not needed:
            return
        # One more forward pass over the (re-readable) source, through the public
        # stream_members() with the held sources as an identity selector, so other
        # members are never opened. Built here for the same reason as the first
        # pass's identity selector: these entries are the coordinator's, so an
        # unmatched one is not reported as MEMBER_SELECTOR_UNMATCHED.
        left = dict(needed)
        selector = CollectionSelector(
            [held.source for held in needed.values()], record=False
        )
        passing = MemberPassImpl(
            reader._stream_members(
                selector, FileCopyPass(streams=True), parent=self.pass_token
            )
        )
        with _closing_pass(passing):
            for member, stream in passing:
                held = left.pop(member.member_id, None)
                try:
                    if held is not None:
                        self._fill_held_source(held, stream)
                finally:
                    self._close(stream)
                if not left:
                    break
        for held in left.values():
            # A re-readable source always comes back; this is the backstop.
            error = ExtractionError(
                "Hardlink source was not found on the second pass",
                member_name=held.source.name,
            )
            self._fail_held_source(held, error)

    def _fill_held_after(self, reader: BaseArchiveReader, exc: BaseException) -> None:
        """Fill the placeholders made before ``exc`` stopped the first pass, as the
        run made those links before it stopped there, then remove the ones left empty.
        An interrupt (not an ``Exception``) and the caller's own exception (raised by
        ``on_progress`` or ``on_source_read``, a cancellation) fill nothing: no second
        pass starts. A failure of the fill rides on ``exc`` as a note: ``exc`` is the
        run's error."""
        try:
            if isinstance(exc, Exception) and not (
                from_source_callback(exc) or self._raised_by_progress(exc)
            ):
                self._fill_held_sources(reader)
        except Exception as fill_exc:  # noqa: BLE001  # kept as a note, not raised
            exc.add_note(
                "Filling the hard links made before the stop also failed: "
                + exception_detail(fill_exc, with_type=True)
            )
        finally:
            self._remove_placeholders()

    def _fill_held_source(self, held: _HeldSource, stream: BinaryIO | None) -> None:
        """Fill the placeholders of ``held`` with the source's bytes from ``stream``.

        The first name still holding the placeholder that takes the content gets it,
        written as any file is (a temp sibling, then a rename onto the placeholder),
        with that link's metadata. The other names are then linked to it, each by its
        own rename. Two kinds of failure are the source's, and fail every name not yet
        made as one group (``_fail_held_source``): the refusal of the source's recorded
        size, and any failure once the copy into the temp file begins. A failure
        before the copy (a directory that refuses the temp file) is that link's own,
        and the content moves to the next name. So is a failure linking another name."""
        live = [link for link in held.links if self._holds_placeholder(link)]
        if not live:
            return
        source = held.source
        pending = list(live)
        source_error: ArchiveyError | OSError | None = None
        # Whether a failure now is the source's rather than the current link's: the
        # recorded-size check runs first, and so does the copy from its first read.
        source_fails = True

        def copy_begins() -> None:
            nonlocal source_fails
            source_fails = True

        def record(error: ArchiveyError | OSError, failed: ExtractionResult) -> bool:
            nonlocal source_error
            # Nothing the second pass runs raises FilterRejectionError.
            assert failed.status is ExtractionStatus.FAILED
            if source_fails:
                source_error = error
                return True  # stopped on or logged below, under the source's name
            link = pending.pop(0)
            self._revise_to_failure(link.result_index, failed.status, error)
            self._remove_placeholder(link)
            return False  # this link's own failure, stopped on or logged as one

        try:
            # The links were counted as entries when their placeholders were placed;
            # the source itself is not an entry on disk.
            self._state.tracker.start_member(source, entry=False)
            self._current = _MemberState(spelled_from=live[0].spelled_from)
            with self._handling(live[0].original, kind="hardlink", record=record):
                self._state.tracker.check_recorded_size()
            source_fails = False
            for link in pending:
                self._forget_source_path(link.path)
            landed: Path | None = None
            while landed is None and pending and source_error is None:
                first = pending[0]
                current = self._current = _MemberState(spelled_from=first.spelled_from)
                # A placeholder counts as free, as a parked copy does, so the
                # landings replace it under every overwrite policy.
                current.parked = {link.physical: link.result_index for link in pending}
                with self._handling(first.original, kind="hardlink", record=record):
                    landed = self._write_file_atomic(
                        stream,
                        first.physical,
                        first.transformed,
                        copy_begins=copy_begins,
                    )
                    self._record_source_path(source.member_id, landed)
                    pending.pop(0)
            if source_error is not None:
                self._fail_held_source(held, source_error, live=pending)
                return
            for link in pending:
                self._link_held(source.member_id, link)
        except BaseException:
            # An error ``_handling`` lets through (a stop on a link's failure, an
            # always-stop limit, an interrupt) leaves placeholders that are no longer
            # ``live``, as they were forgotten as sources above, so the run's own
            # clean-up skips them. Each name that still holds its empty placeholder is
            # removed here; a filled or linked name no longer matches and stays.
            for link in live:
                self._remove_placeholder(link)
            raise
        self._current.parked = {}

    def _link_held(self, source_id: int, link: _HeldLink) -> None:
        """Link ``link``'s placeholder name to its source's filled file, by a rename
        onto the placeholder (``_place_link``). On failure the link alone fails, and
        its empty placeholder is removed."""
        self._current = _MemberState(spelled_from=link.spelled_from)
        self._current.parked = {link.physical: link.result_index}

        def record(error: ArchiveyError | OSError, failed: ExtractionResult) -> bool:
            # A single link's failure, not a source fan-out: no group id.
            self._revise_to_failure(link.result_index, failed.status, error)
            self._remove_placeholder(link)
            return False

        with self._handling(link.original, kind="hardlink", record=record):
            self._place_link(source_id, link.physical, link.transformed)
        self._current.parked = {}

    def _fail_held_source(
        self,
        held: _HeldSource,
        error: ArchiveyError | OSError,
        *,
        live: list[_HeldLink] | None = None,
    ) -> None:
        """The source of ``held`` failed: remove its placeholders, record each of
        their links as FAILED in one group, and stop or log under the source's name."""
        if live is None:
            live = [link for link in held.links if self._holds_placeholder(link)]
        for link in live:
            self._remove_placeholder(link)
        self._record_failure_group(live, error)
        self._current = _MemberState()
        self._stop_or_log(
            error,
            error,
            ExtractionStatus.FAILED,
            kind="orphaned hardlink source",
            name=held.source.name,
        )

    def _remove_placeholder(self, link: _HeldLink) -> None:
        """Remove ``link``'s empty placeholder, if its name still holds it, and give
        the name back: the link was not made."""
        state = self._state
        if not self._is_placeholder_file(link):
            # Something else is there now: it is not this link's to remove.
            return
        try:
            with self._readonly_cleared(link.physical, ours=True):
                os.unlink(long_path(link.physical))
        except OSError as exc:
            self._rebase_os_error(exc)
            logger.warning(
                "Could not remove the empty file left for hardlink %r: %s",
                link.original.name,
                exc,
            )
            return
        self._forget_source_path(link.path)
        state.written_paths.discard(link.physical)
        prior = state.results[link.result_index].path
        if prior is not None:
            state.written_paths.discard(prior)
            claim = state.placements.at_key(self._claimed_key(prior))
            if claim is not None and claim.result_index == link.result_index:
                self._release_claim(prior)

    def _remove_placeholders(self) -> None:
        """Remove every placeholder still empty on the way out of a run that stopped
        before the second pass filled it: its link was not made, so no empty file
        stands for it. Its result stays the one the run recorded."""
        for held in self._state.held.values():
            for link in held.links:
                if self._holds_placeholder(link):
                    self._remove_placeholder(link)

    def _record_failure_group(
        self, group: list[_HeldLink], error: ArchiveyError | OSError
    ) -> None:
        """Record one failed hardlink source as N FAILED results sharing a group id.

        The id is opaque and process-local (``uuid4().hex``): callers compare it for
        equality to join a group and nothing more. Both fields are set together, so a
        partial fill can never look like a group."""
        group_id = uuid.uuid4().hex
        group_size = len(group)
        for link in group:
            self._revise_to_failure(
                link.result_index,
                ExtractionStatus.FAILED,
                error,
                group_id=group_id,
                group_size=group_size,
            )

    def _revise_to_failure(
        self,
        index: int,
        status: ExtractionStatus,
        error: ArchiveyError | OSError,
        *,
        group_id: str | None = None,
        group_size: int | None = None,
    ) -> None:
        """Revise result ``index``, a held link's, to the failure the second pass met.

        Derived from the first-pass result, so every fact the first pass decided
        stays: the path the member asked for (``requested_path``), the entry it
        collided with (``collided_with``) and its name rewrite. Only the outcome
        changes: no path, ``status`` and ``error``, and the failure group when the
        link failed with its source (``_record_failure_group``)."""
        self._set_result(
            index,
            copy_with(
                self._state.results[index],
                path=None,
                status=status,
                error=error,
                failure_group_id=group_id,
                failure_group_size=group_size,
            ),
        )

    def _append_result(self, new: ExtractionResult) -> int:
        """Record ``new`` as the next result, tallied, and return its index."""
        self._tally(None, new.status)
        self._state.results.append(new)
        index = len(self._state.results) - 1
        member_id = new.member._member_id
        if member_id is not None:
            self._state.result_ids[member_id] = index
        return index

    def _set_result(self, index: int, new: ExtractionResult) -> None:
        """Replace recorded result ``index`` with ``new``. The progress tallies count
        the results, so they follow the change; a report already sent is not resent."""
        results = self._state.results
        if results[index].status is not new.status:
            self._tally(results[index].status, new.status)
        results[index] = new

    def _tally(
        self, old: ExtractionStatus | None, new: ExtractionStatus | None
    ) -> None:
        """Move the EXTRACTED and BLOCKED counts from status ``old`` to ``new`` (either
        can be ``None``: no result)."""
        for status, step in ((old, -1), (new, 1)):
            if status is ExtractionStatus.EXTRACTED:
                self._state.members_extracted += step
            elif status is ExtractionStatus.BLOCKED:
                self._state.members_blocked += step

    # --- removals, link rechecks and result revisions ------------------------------

    def _readonly_cleared(
        self, path: Path, *, ours: bool = False
    ) -> contextlib.AbstractContextManager[None]:
        """Let the block replace or remove ``path`` on Windows when this run wrote it
        read-only (``_readonly_cleared_on_windows``). Elsewhere it does nothing."""
        if not _WINDOWS:
            return contextlib.nullcontext()
        return self._readonly_cleared_on_windows(path, ours=ours)

    @contextlib.contextmanager
    def _readonly_cleared_on_windows(
        self, path: Path, *, ours: bool
    ) -> Generator[None, None, None]:
        """``_readonly_cleared`` on Windows. ``ours`` says the caller knows this run
        wrote ``path`` (a parked copy already taken out of ``parked``).

        Windows refuses to replace or unlink a file, or remove a directory, with the
        read-only attribute (``WinError 5``), which a stored mode without write
        permission (``0o444``, ``0o555``) sets; POSIX checks only the parent directory.
        So a later member of the same name replaced the entry on POSIX and failed on
        Windows (``_remove_temp`` handles the same rule for a temp file a write gave up
        on). The attribute is cleared only on a regular file or a directory this run
        wrote (or parked), or a directory it created as a parent that a later member made
        read-only: a read-only entry the caller already had stays protected, as on
        Windows before. A run applies directory modes only when it ends
        (``_apply_directory_metadata``), so a directory it wrote is read-only during
        the run only when something else made it so; the directory case is kept for
        that. The attribute belongs to the file, not the name, so it is
        put back on the other names of a file (hard links this run made) once the block
        is done, and on ``path`` itself if the block fails.
        """
        state = self._state
        st: os.stat_result | None = None
        if (
            ours
            or path in state.written_paths
            or path in state.created_dirs
            or path in self._current.parked
        ):
            with contextlib.suppress(OSError):
                st = os.lstat(long_path(path))
        if (
            st is None
            or not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode))
            or st.st_mode & stat.S_IWRITE
        ):
            yield
            return
        other_name: Path | None = None
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            # One other name is enough to put the attribute back, as it belongs to
            # the file. The run's other names of this file are links to the same
            # source, so only that source's paths are looked at, newest first; a path
            # of another device's copy has another identity and is passed. A path
            # removed before its landing (a non-atomic one) and a superseded copy are
            # forgotten before they are cleared, so for them it is the source they
            # held when forgotten; a path an atomic landing replaces is still
            # recorded under its source. Only a path never recorded as a source looks
            # at every recorded path.
            identity = (st.st_dev, st.st_ino)
            source_id = state.source_of.get(path)
            if source_id is None:
                source_id = state.forgotten_source.get(path)
            candidates: Iterator[Path] = (
                reversed(state.source_paths.get(source_id, {}))
                if source_id is not None
                else (p for paths in state.source_paths.values() for p in paths)
            )
            for other in candidates:
                with contextlib.suppress(OSError):
                    ost = os.lstat(long_path(other))
                    if other != path and (ost.st_dev, ost.st_ino) == identity:
                        other_name = other
                        break
        os.chmod(long_path(path), st.st_mode | stat.S_IWRITE)
        try:
            yield
        except BaseException:
            with contextlib.suppress(OSError):
                # Still the same file: the block failed.
                os.chmod(long_path(path), st.st_mode)
            raise
        if other_name is not None:
            with contextlib.suppress(OSError):
                os.chmod(long_path(other_name), st.st_mode)

    def _old_entry_gone(self, path: Path, how: _OldEntry) -> None:
        """Record that the entry at ``path`` is gone: ``_prepare_destination`` removed
        it (``REMOVED``), or a landing replaced it (``REPLACED``): ``_swap_into_place``
        landed a new entry over it, or ``_place_link`` took over a name that already
        holds its source's file. Called right after the step that did it, and only
        then, so a write that fails before it leaves every record of the old entry as
        it was.

        The entry stops being offered as a hardlink source, and a held link's
        placeholder there stops being live (``_forget_source_path``). The member's
        ``old_entry`` says what happened, for ``_write_member`` to revise the earlier
        member's result and claim if the write then fails. A copy this run parked
        (``_park_earlier_copies``) does not count: its result is already
        ``SUPERSEDED``, and its claim released. Nor does a landing on a name that was
        free."""
        current = self._current
        if path not in current.parked and (
            how is _OldEntry.REMOVED or current.old_entry is _OldEntry.KEPT
        ):
            current.old_entry = how
        if how is _OldEntry.REMOVED:
            current.entry_removed = True
        self._forget_source_path(path)
        owner = current.owner
        if (
            owner is not None
            and owner.path != path
            and self._overwrite is not OverwritePolicy.RENAME
        ):
            # The entry this member took over was claimed under another spelling:
            # through a caller's directory symlink (``alias/f`` is ``real/f``), or a
            # name the filesystem folds to it (a case variant, an 8.3 short name),
            # which ``Placements.owner`` finds by file identity. The records of that
            # spelling name the same entry, so they go too. Not under RENAME:
            # ``owner`` is then the claim the member avoided, and a landing on a free
            # name leaves it alone. The claim names one directory entry, so other
            # hard-link names of the file stay recorded.
            self._forget_source_path(owner.path)

    def _forget_source_path(self, path: Path) -> None:
        """Stop offering ``path`` as a hardlink source: something else is going there.

        ``source_paths`` records where each source member's content was written, and a
        later hardlink to that member is made against it. Once another member replaces
        the entry at that path, it holds that member's content (or is a symlink that
        ``os.link`` would follow), so a link made against it would get the wrong bytes.
        A source left with no path is re-read by the second pass where the source is
        seekable, as an excluded one is. When it held the content of a superseded
        FILE, that content is off the disk now, and stops counting toward the byte cap
        (``superseded_bytes``).
        """
        state = self._state
        placeholder = state.placeholder_at.pop(path, None)
        if placeholder is not None:
            placeholder.live = False
        state.source_identity.pop(path, None)
        source_id = state.source_of.pop(path, None)
        if source_id is None:
            return
        state.forgotten_source[path] = source_id
        paths = state.source_paths[source_id]
        del paths[path]
        if paths:
            return
        del state.source_paths[source_id]
        superseded = state.superseded_bytes.get(source_id)
        if superseded is not None and superseded.counted:
            superseded.counted = False
            state.tracker.refund(superseded.size, entry=False)

    def _resolutions_changed(self, *, created: bool = False) -> None:
        """Forget the cached parent resolutions: a symlink was created or removed.
        A symlink created at a free name changes no ``through_run_link`` answer for
        a name it caches, which is on disk; it can change the answer for a caller's
        symlink whose resolution passed that free name, which
        ``_record_run_symlink`` checks once the link is recorded."""
        self._state.resolved_parents.clear()
        self._state.resolved_last = (None, "")
        if not created:
            self._state.through_run_link.clear()
            self._state.links.forget_caller_walks()

    def _note_link_change(self, path: Path) -> None:
        """Report a symlink or directory at ``path`` replaced or removed this member."""
        self._resolutions_changed()
        self._state.links.note_change(path)

    def _recheck_links(self) -> ArchiveyError | OSError | None:
        """Remove the links this run created that the member just handled made escape.

        Called once per member, before the next one is handled, so no later member
        (or a progress callback) sees an escaping link. A removed link's result
        becomes ``BLOCKED`` in place (``_set_result``).

        It runs in a ``finally``, so it returns the error that must end the run
        instead of raising it, which would replace the member's own error: the
        recheck bound running out, or ``AbortOn.BLOCKED_MEMBER`` with a link removed.
        A symlink the filesystem refused to remove, here or when it was created
        (``_write_symlink``), comes first: it is still on disk and may lead out of
        the destination, so the run ends with that ``OSError``.
        """
        state = self._state
        links = state.links
        if not links.has_changes:
            return self._unremoved_link_error()
        dest_root = state.dest_root
        # The recheck asks a yes/no question; the reason is kept here, per link path,
        # so a loop a later member closed is named as a loop. ``recheck`` reports a
        # link as escaped only when this callback refused it, so every escaped link
        # has an entry: indexed, so a broken invariant raises instead of mislabelling.
        problems: dict[Path, str] = {}

        def escapes(path: Path, target: str) -> bool:
            if self._dry is not None:
                # The link can now resolve through entries of dest that the scratch
                # tree does not hold yet; a real run meets them in dest. A copy made
                # here needs no new recheck of other links: each link copies in all
                # it resolves through here, before its own check.
                self._dry.bring_in_link(path, target)
            problem = _symlink_problem(path, target, dest_root)
            if problem is not None:
                problems[path] = problem
            return problem is not None

        outcome = links.recheck(escapes)
        unremoved = {id(link): exc for link, exc in outcome.unremoved}
        removed = [
            (
                link,
                (
                    f"{problems[link.path]}: a later member changed "
                    "a path it resolves through"
                ),
            )
            for link in outcome.escaped
        ] + [
            (link, "Symlink removed unchecked: the recheck limit was reached")
            for link in outcome.unchecked
        ]
        if removed:
            self._resolutions_changed()
        first: FilterRejectionError | None = None
        for link, message in removed:
            prior = state.results[link.result_index]
            error = FilterRejectionError(
                message,
                member_name=prior.member.name,
                link_target=state.stored_targets.get(link.result_index, link.target),
            )
            first = first or error
            state.written_paths.discard(link.dest_path)
            self._release_claim(link.dest_path)
            if prior.status is ExtractionStatus.EXTRACTED:
                self._set_result(
                    link.result_index,
                    copy_with(
                        prior, path=None, status=ExtractionStatus.BLOCKED, error=error
                    ),
                )
            stuck = unremoved.get(id(link))
            if stuck is None:
                logger.warning("Removed symlink %r: %s", prior.member.name, error)
                continue
            self._rebase_os_error(stuck)
            stuck.add_note(
                f"Could not remove symlink {quoted(prior.member.name)}, which is "
                f"still on disk: {error}"
            )
            state.unremoved_links.append(stuck)
        unremoved_error = self._unremoved_link_error()
        if unremoved_error is not None:
            return unremoved_error
        if outcome.unchecked:
            return AlwaysStopResourceLimitError(
                f"Symlink recheck limit reached: max_entries={self._limits.max_entries}"
            )
        if first is not None and AbortOn.BLOCKED_MEMBER in self._abort_on:
            return first
        return None

    def _unremoved_link_error(self) -> OSError | None:
        """The first error from removing an escaping symlink this run left on disk, or
        ``None``. Returned once: the run ends with it."""
        unremoved = self._state.unremoved_links
        if not unremoved:
            return None
        first = unremoved[0]
        unremoved.clear()
        return first

    def _replaced_unrouted(self) -> _Claim | None:
        """Under TRUSTED, the claim of the file at this member's destination when its
        member's result must stop naming it, or ``None``.

        TRUSTED reports no collision, so ``_resolve_collision`` routes no prior claim
        and an earlier member keeps its result when a case variant lands on its file.
        Two are different. A member that lands on the very path of an earlier one
        (``/a``, re-rooted, then ``a``) has replaced it on every filesystem, so two
        results never both say EXTRACTED there. And a partial file
        ``OnError.KEEP_PARTIAL`` kept: its FAILED result must stop naming a path that
        now holds the later member's content. The owner ``_resolve_collision``
        found is the claim of the file there now (``Placements.owner``), so a name
        the filesystem keeps apart finds nothing and both results stand."""
        if self._policy is not ExtractionPolicy.TRUSTED:
            return None
        claim = self._current.owner
        if claim is None:
            return None
        if self._current.owner_by_key:
            return claim
        earlier = self._state.results[claim.result_index]
        if earlier.status is not ExtractionStatus.FAILED or earlier.path is None:
            return None
        return claim

    def _retire_owner(self) -> bool:
        """Under REPLACE, retire the claim of the file this member's destination held
        (``_MemberState.owner``) once that file is gone: a directory landed over it,
        or the member removed it and then failed. Any other member that lands
        retires it when it claims its own path (``_register_collision_key`` ->
        ``Placements.land``). Whether a claim was retired."""
        owner = self._current.owner
        if owner is None or self._overwrite is not OverwritePolicy.REPLACE:
            return False
        return self._state.placements.retire(owner)

    def _settle_orphans(self) -> None:
        """First settle the directory results a take-back removed during the unit
        (``_settle_taken_back_dirs``). Then settle the claims that died during the
        unit just handled (``Placements.orphans``): a claim's own result, which stays
        EXTRACTED under TRUSTED when a directory lands over its file, and its tenants,
        case variants that shared its entry.

        All of them share one entry, so one look at it settles the group, whatever
        its size. Gone: each still EXTRACTED is revised to OVERWRITTEN, a REPLACE took
        it, whatever removed it (a refused link that cleared it, an anti-item, the
        parked copy it shared being dropped). Still there: they stay EXTRACTED, as a
        case variant landing over the entry leaves them, and the group is recorded
        with what holds the entry now, to be settled again when that goes: the claim
        on its file, which adopts it, or the run's directory there.
        """
        placements = self._state.placements
        self._settle_taken_back_dirs()
        orphans = placements.take_orphans()
        if not orphans:
            return
        for dead in {id(claim): claim for claim in orphans}.values():
            try:
                st = os.lstat(long_path(dead.path))
            except OSError:
                self._revise_group(dead)
                continue
            if stat.S_ISDIR(st.st_mode):
                if st.st_ino == 0:
                    # Not identifiable (``_settle_removed_directory``).
                    continue
                self._state.groups_by_dir.setdefault((st.st_dev, st.st_ino), []).append(
                    dead
                )
                continue
            holder = placements.by_identity(dead.path)
            if holder is not None and holder is not dead:
                holder.tenants.add(dead.result_index)
                holder.tenants.adopt(dead.tenants)

    def _settle_taken_back_dirs(self) -> None:
        """Settle the directory results whose directory a take-back removed
        (``taken_back_dirs``): one whose path is gone is revised to OVERWRITTEN, and one
        whose path is a directory again is recorded under its new identity. A path
        that holds something other than a directory is left as it is: a take-back is
        made only for a later directory of the same name, which makes the directory
        again."""
        state = self._state
        pending, state.taken_back_dirs = state.taken_back_dirs, []
        for index in pending:
            result = state.results[index]
            if result.status is not ExtractionStatus.EXTRACTED or result.path is None:
                continue
            try:
                st = os.lstat(long_path(result.path))
            except OSError:
                self._revise_to_overwritten(index)
                continue
            if stat.S_ISDIR(st.st_mode) and st.st_ino:
                state.dirs_by_id.setdefault((st.st_dev, st.st_ino), []).append(index)

    def _revise_group(self, dead: _Claim) -> None:
        """Revise to OVERWRITTEN the results of ``dead``'s group still EXTRACTED: its
        own and its tenants'. Their shared entry is gone."""
        results = self._state.results
        for index in (dead.result_index, *dead.tenants):
            if results[index].status is ExtractionStatus.EXTRACTED:
                self._revise_to_overwritten(index)

    def _mark_overwritten(self, prior: _Claim | None) -> None:
        """Revise a clobbered member's result to OVERWRITTEN: its content is gone.

        Called once the caller knows the earlier member lost its destination — either
        because a later REPLACE landed on it, or because a REPLACE cleared it and then
        failed. A hardlink held for the second pass replaces an earlier write at its
        place in archive order, as a made one does."""
        if prior is None or self._overwrite is not OverwritePolicy.REPLACE:
            return
        self._revise_to_overwritten(prior.result_index)

    def _record_written_dir(self, path: Path, index: int) -> None:
        """Record directory result ``index`` as reporting the directory at ``path``
        (``written_dirs``), and under TRUSTED by its identity too (``dirs_by_id``)."""
        state = self._state
        state.written_dirs.setdefault(self._collision_key(path), []).append(index)
        if self._policy is ExtractionPolicy.TRUSTED:
            with contextlib.suppress(OSError):
                st = os.lstat(long_path(path))
                if st.st_ino:
                    state.dirs_by_id.setdefault((st.st_dev, st.st_ino), []).append(
                        index
                    )

    def _defer_removed_directory(self, st: os.stat_result, *, taken_back: int) -> None:
        """Hand over what was recorded on the directory ``st`` described, which a
        take-back just removed, to be settled once the member that took it back is
        handled (``_settle_orphans``): that member may make the directory again (a
        one-pass read writes ``a/`` and takes it back for the next ``a/``, where random
        access writes only the last), and then nothing on it lost its entry. The
        directory result ``taken_back`` is left to its caller, which supersedes it."""
        if st.st_ino == 0:
            return
        state = self._state
        file_id = (st.st_dev, st.st_ino)
        state.placements.orphans.extend(state.groups_by_dir.pop(file_id, ()))
        state.taken_back_dirs.extend(
            index for index in state.dirs_by_id.pop(file_id, ()) if index != taken_back
        )

    def _settle_removed_directory(
        self,
        st: os.stat_result,
        *,
        taken_back: int | None = None,
        groups_only: bool = False,
    ) -> None:
        """Settle what was recorded on the directory ``st`` described, which this run
        just removed: the groups whose entry it held (``groups_by_dir``) and, under
        TRUSTED, the directory results of case variants that reached it
        (``dirs_by_id``). Each whose entry is gone is revised to OVERWRITTEN; a
        directory result ``taken_back`` is left to its caller, which supersedes it.
        An anti-item's removal settles the groups only (``groups_only``): the
        directory results it deletes keep the status an anti-item leaves them.
        Looked up by identity, so only what was on this directory is visited, and
        all of it is forgotten, so a directory made later at a reused inode inherits
        none of it. With inode 0 the directory cannot be identified, so nothing
        recorded on it is settled: those results stay EXTRACTED, as at base."""
        if st.st_ino == 0:
            return
        state = self._state
        file_id = (st.st_dev, st.st_ino)
        for dead in state.groups_by_dir.pop(file_id, ()):
            if not os.path.lexists(long_path(dead.path)):
                self._revise_group(dead)
        # Dropped in every case: a directory written later at a reused inode must not
        # inherit them.
        directory_results = state.dirs_by_id.pop(file_id, ())
        if groups_only:
            return
        for index in directory_results:
            result = state.results[index]
            if (
                index != taken_back
                and result.status is ExtractionStatus.EXTRACTED
                and result.path is not None
                and not os.path.lexists(long_path(result.path))
            ):
                self._revise_to_overwritten(index)

    def _revise_removed_directory(self, removed: Path, st: os.stat_result) -> None:
        """Revise the directory results this run wrote at ``removed`` to OVERWRITTEN.

        Looked up by collision key, so a result that reached the same directory through
        a symlink or a case variant is found. A casefolded key can also cover a
        different directory on a case-sensitive filesystem (``X/`` beside ``x/``), so a
        result is revised only when its own path is gone; the others stay recorded.
        What else was recorded on the directory (``st``, its ``lstat`` before the
        removal) is settled by identity (``_settle_removed_directory``): under TRUSTED,
        whose keys keep case variants apart, ``sym A -> a`` removes ``a/`` on a
        case-insensitive filesystem."""
        key = self._collision_key(removed)
        indices = self._state.written_dirs.pop(key, None)
        if indices:
            kept: list[int] = []
            for index in indices:
                path = self._state.results[index].path
                if path is not None and os.path.lexists(long_path(path)):
                    kept.append(index)
                else:
                    self._revise_to_overwritten(index)
            if kept:
                self._state.written_dirs[key] = kept
        self._settle_removed_directory(st)

    def _revise_to_overwritten(self, index: int) -> None:
        """Revise result ``index`` to OVERWRITTEN, keeping where it had written."""
        clobbered = self._state.results[index]
        if clobbered.status is ExtractionStatus.SUPERSEDED:
            # A superseded copy still on disk (a file the filesystem would not remove, or
            # a directory other members were written into): it keeps its status.
            return
        if clobbered.status is ExtractionStatus.FAILED:
            # A partial file ``OnError.KEEP_PARTIAL`` kept: it is gone, and the member
            # still failed.
            self._set_result(
                index,
                copy_with(
                    clobbered,
                    path=None,
                    requested_path=(
                        clobbered.requested_path
                        if clobbered.requested_path is not None
                        else clobbered.path
                    ),
                ),
            )
            return
        # The clobbered member was tallied as EXTRACTED when it completed, and is
        # no longer: ``_set_result`` moves the tally, or the final report would claim
        # more extracted members than ``results`` contains.
        self._set_result(
            index,
            copy_with(
                clobbered,
                path=None,
                status=ExtractionStatus.OVERWRITTEN,
                requested_path=(
                    clobbered.requested_path
                    if clobbered.requested_path is not None
                    else clobbered.path
                ),
            ),
        )

    # --- filesystem helpers --------------------------------------------------------

    def _is_callers_entry(self, path: Path, st: os.stat_result) -> bool:
        """Whether the entry at ``path`` (``st`` its ``lstat``) was there before this
        run, rather than written or created by it."""
        state = self._state
        if self._run_wrote(path) or path in state.created_dirs:
            return False
        return not (stat.S_ISDIR(st.st_mode) and self._is_run_directory(path, st))

    def _run_wrote(self, path: Path) -> bool:
        """Whether this run wrote the entry at ``path``, however the archive spelled
        it: ``s/d`` written through the caller's ``s -> e`` is the entry at
        ``e/d``. The collision map finds the claim where its file was written, and
        the claim counts at that physical path (``_Claim.physical``), or under a name
        the filesystem gives that same file (a case variant where case is folded),
        and not where ``s/d`` resolves after the caller's ``s`` is replaced."""
        state = self._state
        written_paths = state.written_paths
        if path in written_paths:
            return True
        placements = state.placements
        if not placements or not path.is_relative_to(state.dest):
            return False
        claim = placements.at_key(self._collision_key(path))
        if (
            claim is not None
            and claim.path in written_paths
            and claim.physical == self._physical_path(path)
        ):
            return True
        # Another name of the claimed file itself: a case variant on a case-insensitive
        # filesystem, under any policy, matched by identity (``Placements``). A case
        # variant that is another file, on a case-sensitive filesystem, is not one.
        if not self._occupied(path):
            return False
        alias = placements.by_identity(path)
        return alias is not None and alias.path in written_paths

    def _occupied(self, path: Path) -> bool:
        """Whether ``path`` holds an entry, not counting a parked superseded copy."""
        return path not in self._current.parked and os.path.lexists(long_path(path))

    def _ensure_dest_root(self, dest: Path) -> bool:
        """Ensure ``dest`` is a directory to extract into, creating it if absent; under
        ``dry_run``, only refuse a ``dest`` a real run would refuse
        (``DryRun.check_creatable``). Returns whether this call created it, or under
        ``dry_run`` whether a real run would have.

        A dest that resolves to a directory — a real directory or a symlink pointing at
        one — is reused, and members land inside the resolved target (``run`` resolves
        ``dest`` before writing). This matches ``tar -C``/``unzip -d`` and leaves the
        caller's symlink in place; the dest root is trusted (unlike archive-internal
        symlinks, which are never written through).

        A dest that exists as anything else — a regular file, a symlink to a file, a
        dangling symlink — is a hard error regardless of ``OverwritePolicy``: we never
        delete it. Extraction is not an invitation to remove a path the caller pointed at
        by mistake (e.g. a CLI given a file argument where a directory was meant).
        """
        named = dest if self._dry is None else self._dry.named_dest
        # A real directory or a symlink resolving to one: reuse / follow.
        if os.path.isdir(long_path(named)):
            return False
        # ``lexists`` (not ``exists``) so a dangling symlink is caught here rather than
        # surfacing as a raw FileExistsError from ``mkdir`` below.
        if os.path.lexists(long_path(named)):
            raise ExtractionError(
                f"Destination exists and is not a directory: {display_path(named)}"
            )
        if self._dry is not None:
            self._dry.check_creatable()
        else:
            make_dirs(dest)
        return True

    def _makedirs(self, path: Path, member: ArchiveMember) -> None:
        """``os.makedirs(path, exist_ok=True)`` for ``member``, typed when the archive
        itself is in the way.

        A file member ``d`` followed by ``d/f`` (or a directory ``d/y``) cannot both be
        extracted, and the conflict is in the archive, not in the filesystem. So when
        creating the directories fails and one of the components is a non-directory
        that this run wrote, the member gets an ``ExtractionError`` that names that
        component, a per-member failure like any other. A non-directory that was in
        ``dest`` before the run met ``OverwritePolicy`` before this
        (``_make_room_for_parents``), so any other failure is the filesystem's, and
        propagates unchanged.
        """
        if _is_real_directory(path):
            # ``os.makedirs`` would create nothing, and nothing below would change. One
            # ``lstat`` instead of four calls.
            return
        try:
            # The directories this run creates, nearest the root first: a directory
            # member naming one later is not the caller's (``_is_callers_directory``).
            made = [Path(component) for component in make_dirs(path)]
        except (FileExistsError, NotADirectoryError, FileNotFoundError) as exc:
            # FileNotFoundError too: Windows can report a directory created under a file
            # as a missing path. Nearest the root first, because that component is the
            # one that stops the rest.
            for component in (*reversed(path.parents), path):
                if self._run_wrote(component) and not os.path.isdir(
                    long_path(component)
                ):
                    raise ExtractionError(
                        f"Cannot create {quoted(member.name)}: "
                        f"{quoted(self._rel_name(component))} is a "
                        "non-directory already extracted from this archive",
                        member_name=member.name,
                    ) from exc
            raise
        self._state.created_dirs.update(made)
        # Nearest the root first, so each resolution extends its parent's
        # (``_extend_resolved_parent``).
        for component in made:
            self._note_run_directory(component)

    def _is_callers_directory(self, path: Path) -> bool:
        """Whether ``path`` is a directory that was there before this run: the
        destination root unless this run created it, or a directory this run neither
        wrote nor created (``_is_run_directory``). The root is decided by name, as it
        may be the caller's symlink to a directory."""
        state = self._state
        if path == state.dest:
            return path not in state.created_dirs
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return False
        return (
            stat.S_ISDIR(st.st_mode)
            and not is_link(path, st)
            and not self._is_run_directory(path, st)
        )

    def _note_run_directory(self, path: Path) -> None:
        """Record that this run wrote or created the directory at ``path``."""
        self._state.run_dirs.setdefault(self._physical_key(path), set()).add(
            self._physical_path(path)
        )

    def _is_run_directory(self, path: Path, st: os.stat_result) -> bool:
        """Whether the directory at ``path`` (``st`` its ``lstat``) is one this run
        wrote or created, under any spelling: through a caller's symlink
        (the same physical path), or a case variant on a case-insensitive filesystem
        under every policy (one recorded under the same ``_physical_key`` that is the
        same directory). Where
        the filesystem reports inode 0, a case variant cannot be told from another
        directory and is taken for the caller's, which keeps its mode."""
        recorded = self._state.run_dirs.get(self._physical_key(path))
        if not recorded:
            return False
        if self._physical_path(path) in recorded:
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

    def _prepare_destination(
        self,
        member: ArchiveMember,
        dest_path: Path,
        *,
        atomic: bool = False,
        swaps: bool = False,
    ) -> bool:
        """Apply the OverwritePolicy. Returns True to proceed with creation, False to
        skip (SKIP over an existing entry). Raises ExtractionError under ERROR when the
        entry exists, under REPLACE when it is a directory that is not empty, and under
        RENAME when a SYMLINK or DIRECTORY member finds an entry at the free name
        collision resolution gave it. Uses lstat semantics so a dangling symlink counts
        as existing.

        ``atomic=True`` is used for FILE and HARDLINK writes, which land via
        ``os.replace()`` over the destination (see ``_write_file_atomic`` /
        ``_place_link``): under REPLACE this leaves an existing **file or symlink** in
        place for that atomic swap (so the old data survives until the new entry is fully
        built, and a symlink is replaced, never written through), removing only an
        existing empty **directory** first — ``os.replace`` cannot overwrite a directory.
        ``atomic=False`` (DIR) keeps the plain unlink-then-create: a directory cannot be
        renamed over a file at all. ``swaps=True`` (SYMLINK) leaves an existing file or
        symlink under REPLACE in place as ``atomic`` does, for ``_write_symlink`` to
        check the link and then swap it in (``_swap_link_into_place``). A parked copy
        is removed up front still, as it goes whatever the link does
        (``_drop_parked_copies``), and RENAME treats the landing as a non-atomic one."""
        try:
            st = os.lstat(long_path(dest_path))
        except (OSError, ValueError):  # the same errors ``os.path.lexists`` absorbs
            return True
        existing = st.st_mode
        is_directory = self._merges_directory(dest_path, st)
        # Replacing a symlink or a directory can move where an earlier link resolves;
        # the member's handler rechecks the links once the member is done.
        moves_links = stat.S_ISLNK(existing) or stat.S_ISDIR(existing)
        # A parked copy of this name (``_park_earlier_copies``) skips the policy: the
        # member replaces it under any policy, as random access would never have
        # written it.
        parked = dest_path in self._current.parked
        if not parked:
            # A real directory recreated as a directory is fine under any policy. So is
            # the destination root, which only a directory member can name
            # (``filters.check_universal``).
            if member.type == MemberType.DIRECTORY and is_directory:
                return True
            if self._overwrite is OverwritePolicy.ERROR:
                raise self._already_exists(dest_path, member)
            if self._overwrite is OverwritePolicy.SKIP:
                return False
            if self._overwrite is OverwritePolicy.RENAME:
                # Collision resolution gave this member a free name (a directory
                # member too when a file or symlink holds its name), so an entry here
                # appeared after that check: another writer's, never removed. A FILE
                # or HARDLINK lands on the next free name (``_land_on_free_name``). A
                # SYMLINK or DIRECTORY is created at its final name, so it fails as
                # the ERROR clash, as it does when the name is taken after this check
                # (``_taken_after_check``).
                if atomic:
                    return True
                raise self._already_exists(dest_path, member)
            if self._overwrite is not OverwritePolicy.REPLACE:
                # What follows destroys the existing entry, so a policy nobody taught
                # this chain must not inherit it: an unknown member stops here.
                assert_never(self._overwrite)
            # REPLACE: never write-through a symlink. For an atomic FILE write,
            # os.replace handles a file/symlink target atomically, so only a real
            # directory must be removed up front. Otherwise unlink a symlink/file (bytes
            # never follow the link). A directory is removed only when it is empty.
            if is_directory:
                # Only an empty directory is removed, as GNU tar does without
                # --recursive-unlink. Removing a tree takes the members this run wrote
                # into it, which would then still report EXTRACTED, and the caller's
                # own files when the directory was already there.
                with os.scandir(long_path(dest_path)) as entries:
                    if next(entries, None) is not None:
                        raise ExtractionError(
                            f"Destination is a directory that is not empty: "
                            f"{display_path(self._shown(dest_path))}",
                            member_name=member.name,
                        )
                self._note_link_change(dest_path)
                with self._readonly_cleared(dest_path):
                    os.rmdir(long_path(dest_path))
                # Its member's metadata has no directory left to go on.
                self._drop_pending_dir(dest_path)
                self._old_entry_gone(dest_path, _OldEntry.REMOVED)
                # A directory member of this run that wrote it no longer has it, so its
                # result is revised (directories are never claimed, so there is no
                # claim to hand over; ``_resolve_collision`` set this member's
                # ``collided_with`` from ``_run_directory_at``).
                self._revise_removed_directory(dest_path, st)
                return True
        # Reached by a parked copy of this name (never a directory), and by REPLACE
        # over an existing file or symlink.
        if moves_links:
            self._note_link_change(dest_path)
        kept = atomic or (swaps and not parked)
        if not kept:
            with self._readonly_cleared(dest_path):
                os.unlink(long_path(dest_path))
            self._old_entry_gone(dest_path, _OldEntry.REMOVED)
        elif not parked:
            # Left for the landing to replace (``_swap_into_place``), a directory link
            # on Windows too, which it removes last (``_replace_entry``). Until it does,
            # the entry keeps its content, so it stays a hardlink source, and a held
            # link's placeholder there stays to be filled, whatever the write does.
            self._current.old_entry = _OldEntry.KEPT
        return True

    def _write_file_atomic(
        self,
        stream: BinaryIO | None,
        dest_path: Path,
        member: ArchiveMember,
        *,
        staged: Path | None = None,
        copy_begins: Callable[[], None] | None = None,
        keep_partial: bool = False,
    ) -> Path:
        """Write a FILE by streaming into a temp sibling, applying ``member``'s metadata,
        then moving it onto ``dest_path`` (``_swap_into_place``: ``os.replace``, or a
        link or rename that refuses a taken name) — atomic, so a mid-stream failure
        never truncates or removes an existing destination (only the temp is discarded),
        and the target name never appears half-written. The temp lives in the destination
        directory so the rename stays on one filesystem. When the second pass fills a
        held hardlink's placeholder, ``member`` is the *link's* transformed copy, so the
        file carrying the content gets the link's (policy-capped) mode, not the source's.

        Under TRUSTED, a member with no stored mode gets the mode an ordinary file
        creation would, ``0o666`` less the umask, rather than the private ``0o600`` of
        ``_new_temp_file``. Nothing chmods it afterwards, so the temp's creation mode is the file's
        final mode. STRICT and STANDARD give a mode-less member their own default instead
        (see ``_effective_mode``), so this arm is TRUSTED's alone.

        ``staged`` is the member's data as a pass staged it (``_stage_then_place``),
        created at the ordinary creation mode. It gets ``member``'s metadata and lands
        by the same swap, and ``stream`` is not read: nothing is copied, and nothing is
        counted again, since its bytes were counted when it was staged. Where the swap
        cannot rename it (another filesystem mounted inside the destination), it is
        copied, uncounted, as any stream is.

        ``copy_begins`` is called once the temp file exists, just before the first
        read of ``stream``: the hard-link fill blames a failure from then on on the
        source, not the link (``_fill_held_source``). A staged write copies nothing, so
        the two are never passed together.

        Returns the name the file landed on: ``dest_path``, or under RENAME another
        free name when another writer took ``dest_path`` first (``_land_on_free_name``).
        Under SKIP, such a name raises ``_NameTakenSince``.

        ``keep_partial`` lets ``OnError.KEEP_PARTIAL`` keep the file when the copy
        fails part-way (``_keeps_partial``) and wrote at least one byte: the temp file
        lands by the same swap, with none of ``member``'s metadata, and
        ``_PartialKept`` is raised with where it landed. When the swap fails too, the
        temp file is removed and the copy's error raised, as without it."""
        assert copy_begins is None or staged is None
        if staged is not None:
            return self._land_staged(staged, dest_path, member)
        precounted = self._current.precounted
        # Every check that could still skip the member has passed, so a member whose
        # recorded size is already over the ratio is refused before any temp file
        # exists. A precounted member was checked when it was staged.
        if not precounted:
            self._state.tracker.check_recorded_size()
        if self._effective_mode(member) is None:
            tmp = self._temp_sibling(self._parent(dest_path))
            fd = _open_new_file(tmp, 0o666)
        else:
            # Write straight into the new file's fd (no close+reopen). Its 0o600 keeps
            # the content private until the chmod below.
            fd, tmp = self._new_temp_file(self._parent(dest_path))
        if keep_partial:
            self._return_failed_chunks(stream)
        try:
            try:
                # The buffer size is given so that ``open`` does not ask whether the new
                # file is a terminal.
                with os.fdopen(fd, "wb", io.DEFAULT_BUFFER_SIZE) as dst:
                    if copy_begins is not None:
                        copy_begins()
                    # A dry run reads and verifies the body like a real one; only the
                    # bytes go nowhere, and the file is left empty.
                    self._copy_to_fileobj(
                        stream,
                        dst if self._dry is None else self._dry.sink,
                        None if precounted else self._state.tracker,
                        emit_progress=self._current.emit_progress,
                    )
            except (ArchiveyError, OSError) as exc:
                if keep_partial and self._keeps_partial(exc):
                    self._land_partial(tmp, dest_path, member, exc)
                raise
            self._apply_metadata(tmp, member)
            return self._swap_into_place(tmp, dest_path, member, fresh=True)
        except _PartialKept:
            # The temp file is the partial file now, at the name it landed on.
            raise
        except BaseException:
            # os.replace consumes the temp on success; on any earlier failure remove it so
            # no .archivey-tmp-* file is left behind (the existing destination is untouched).
            try:
                _remove_temp(tmp)
            except FileNotFoundError:
                pass
            except OSError as unlink_exc:
                self._rebase_os_error(unlink_exc)
                logger.warning(
                    "Could not remove %r, staged for %r: %s",
                    str(self._shown(tmp)),
                    member.name,
                    unlink_exc,
                )
            raise

    def _return_failed_chunks(self, stream: BinaryIO | None) -> None:
        """Have ``stream`` read at ``PartialDataRecovery.ALL`` when the write may keep
        a partial file (``_keeps_partial``): the read whose check fails returns its
        bytes and the next read raises, so a member whose only damage is a failed check
        keeps every byte. A stream of no member handle (a staged copy) has no
        verifier to set."""
        if self._on_error is not OnError.KEEP_PARTIAL or self._dry is not None:
            return
        set_level = getattr(stream, "return_failed_chunks", None)
        if set_level is not None:
            set_level()

    def _land_partial(
        self,
        tmp: Path,
        dest_path: Path,
        member: ArchiveMember,
        exc: ArchiveyError | OSError,
    ) -> None:
        """Land the partial file ``tmp`` of a copy that failed with ``exc`` on
        ``dest_path`` and raise ``_PartialKept``, for ``_write_file_atomic``. Returns,
        landing nothing, when ``tmp`` is empty or the landing fails: the caller then
        removes ``tmp`` and raises ``exc``."""
        try:
            if os.stat(long_path(tmp)).st_size == 0:
                return
            landed = self._swap_into_place(tmp, dest_path, member, fresh=True)
        except (ArchiveyError, OSError, _NameTakenSince) as landing_exc:
            if isinstance(landing_exc, OSError):
                self._rebase_os_error(landing_exc)
            logger.debug(
                "Could not keep the partial file of %r: %s", member.name, landing_exc
            )
            return
        raise _PartialKept(landed, exc) from exc

    def _land_staged(
        self, staged: Path, dest_path: Path, member: ArchiveMember
    ) -> Path:
        """Land the staged file ``staged`` on ``dest_path`` (``_write_file_atomic``),
        returning the name it landed on."""
        self._apply_metadata(staged, member)
        try:
            return self._swap_into_place(staged, dest_path, member)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
        tmp = self._temp_sibling(dest_path.parent)
        try:
            with (
                open(long_path(staged), "rb") as src,
                os.fdopen(_open_new_file(tmp, 0o600), "wb") as dst,
            ):
                self._copy_to_fileobj(src, dst, None)
            self._apply_metadata(tmp, member)
            if self._effective_mode(member) is None:
                os.chmod(
                    long_path(tmp), stat.S_IMODE(os.stat(long_path(staged)).st_mode)
                )
            landed = self._swap_into_place(tmp, dest_path, member)
        except BaseException:
            with contextlib.suppress(OSError):
                _remove_temp(tmp)
            raise
        with contextlib.suppress(OSError):
            os.unlink(long_path(staged))
        return landed

    @staticmethod
    def _copy_to_fileobj(
        stream: BinaryIO | None,
        dst: BinaryIO,
        tracker: BombTracker | None,
        emit_progress: Callable[[], None] | None = None,
    ) -> None:
        """Copy ``stream`` into the already-open ``dst`` in chunks, counting each toward the
        bomb tracker. Cleanup of a partial ``dst`` on failure is the caller's job.

        When ``emit_progress`` is set, it is invoked after each full ``_CHUNK`` that
        more data follows, so callers can report intra-member progress (~1
        callback/MiB). The last chunk is left to the coordinator's terminal per-member
        report, so only that one says that all of the member is written. Pass ``None``
        (the default) for the zero-cost path.
        """
        if stream is None:
            # A backend bug, not an empty file: a zero-byte FILE still has a stream.
            # Both FILE write paths come through here, so this fails the member in
            # either pass rather than writing an empty file.
            raise ExtractionError(
                "FILE member has no data stream to extract (backend returned stream=None)"
            )
        # The chunk before this one was full, and is still to be reported: the read
        # after it tells whether it was the last. The tracker counts only that far until
        # then.
        report_due = False
        while True:
            chunk = stream.read(_CHUNK)
            if not chunk:
                break
            if report_due and emit_progress is not None:
                emit_progress()
            if tracker is not None:
                tracker.count(len(chunk))
            dst.write(chunk)
            report_due = len(chunk) == _CHUNK

    def _place_link(
        self, source_id: int, new_path: Path, member: ArchiveMember
    ) -> Path:
        """Create ``new_path`` as a hardlink to the source's content, trying the
        source's recorded on-disk paths (``source_paths``) newest first; when none takes
        the link for a reason of its own (see ``_link_refused_here``), copy from an
        existing path. ``_make_room`` leaves every one of those paths recorded, as it
        removes no file for an atomic landing (``_OldEntry.KEPT``), so they are read
        live rather than copied for each link, which would make a fan-out of n links
        cost n² steps. Records ``new_path`` under ``source_id`` so a later same-device
        link can reuse it — which is what keeps a fan-out across one device boundary to
        a single copy per device rather than one per link, and a fan-out past the
        link-count limit to one copy per full file. ``_record_source_path`` keeps each
        path once, as the newest.

        The first path at the link-count limit ends the search with a copy. The paths
        recorded before it are older names of the same file, of a file that filled up
        before it, or of a copy on another device, which could not take this link
        either (``EMLINK`` means the destination is on the full file's device). So
        trying each would fail too, and would cost a failed call per recorded path for
        every later link: quadratic in the number of links an archive declares. A file
        that dropped below the limit since (a later member replaced one of its names) is
        not tried again, which costs at most an extra copy.

        The copy is a real write of the source's full size, so it goes through
        ``tracker`` and counts toward ``max_extracted_bytes``; a link adds no bytes.
        It is written into a new file, not ``shutil.copy2``'d, so it carries this
        member's metadata alone, never the source file's mode.

        The link is built at a temp sibling and ``os.replace``d into place, the same way
        a FILE write lands: ``os.link`` needs a free name, so the alternative is to
        unlink an existing destination first and leave a hole if the link then fails.
        ``os.replace`` moves the link itself and never follows the entry it replaces, so
        a destination symlink is replaced rather than written through. Returns the name
        the link landed on, which under RENAME can be another free name
        (``_land_on_free_name``); that is the name recorded."""
        if _recorded_as_spelled(
            new_path, self._state.source_paths.get(source_id, {})
        ) and self._source_path_current(new_path):
            # The link lands, under the same spelling (``_recorded_as_spelled``), on
            # a path that already holds its source's content (a link onto its
            # source's own name, such as ``hard s -> s`` when streaming). The callers'
            # ``_make_room`` ran with ``atomic=True``, which leaves an existing file
            # for the swap, so the file is still in place and there is nothing to
            # link. It counts only while it is still the recorded file: one a member
            # replaced under another spelling holds that member's bytes. The link
            # still takes the name over with no filesystem call, so the old entry's
            # records go as for a swap: a held link's placeholder there now belongs
            # to this link, and the earlier link's is no longer live.
            self._old_entry_gone(new_path, _OldEntry.REPLACED)
            self._record_source_path(source_id, new_path)
            return new_path
        # Each path was a regular file this run wrote. ``_forget_source_path`` drops
        # one once another member replaces it under the same spelling;
        # ``_drop_replaced_source_paths`` and the check below catch one replaced under
        # another spelling (a case variant), by its recorded inode. ``new_path`` can be
        # stale too: the check above takes it only while it is still the recorded file,
        # and the check below forgets it when it is not. The check also matters because
        # ``os.link`` follows a symlink (``follow_symlinks=False`` is not available on
        # every platform): a link made through one would name a file this run did not
        # write. Checked one path at a time as the loop reaches it, so the common case,
        # where the newest path links, checks one path however many links name it.
        tmp = self._temp_sibling(new_path.parent)
        # The source path ``tmp`` is a hard link to, once one took it.
        linked_from: Path | None = None
        try:
            copied = False
            linked = False
            at_link_limit = False
            copy_from: Path | None = None
            # Nothing below changes ``source_paths`` before the loop ends: a path
            # found replaced is forgotten after it.
            stale: list[Path] = []
            for candidate in reversed(self._state.source_paths.get(source_id, {})):
                if not self._source_path_current(candidate):
                    stale.append(candidate)
                    continue
                if copy_from is None:
                    copy_from = candidate
                try:
                    os.link(long_path(candidate), long_path(tmp))
                except OSError as exc:
                    if not _link_refused_here(exc):
                        raise
                    if _at_link_limit(exc):
                        at_link_limit = True
                        break
                    continue
                linked = True
                linked_from = candidate
                break
            for path in stale:
                self._forget_stale_source_path(path)
            if not linked:
                if copy_from is None:
                    raise ExtractionError(
                        "Hardlink source is no longer on disk as a regular file",
                        member_name=member.name,
                    )
                # No usable path took a link: fall back to a copy.
                # Created private when a mode follows (as ``_new_temp_file`` does), at the ordinary
                # creation mode when none does, the same as a FILE write.
                create_mode = (
                    0o600 if self._effective_mode(member) is not None else 0o666
                )
                with (
                    open(long_path(copy_from), "rb") as src,
                    os.fdopen(_open_new_file(tmp, create_mode), "wb") as dst,
                ):
                    while chunk := src.read(_CHUNK):
                        self._state.tracker.count_copy(
                            len(chunk), at_link_limit=at_link_limit
                        )
                        dst.write(chunk)
                copied = True
            if copied:
                # Applied before the swap, so the final name never appears with the
                # source's metadata instead of this member's.
                self._apply_metadata(tmp, member)
            landed = self._swap_into_place(tmp, new_path, member)
        except BaseException:
            with contextlib.suppress(OSError):
                _remove_temp(tmp, shares_with=linked_from)
            raise
        self._record_source_path(source_id, landed)
        return landed

    def _record_source_path(self, source_id: int, path: Path) -> None:
        """Record ``path`` as the newest on-disk path holding ``source_id``'s content.

        A path holds one file, so it belongs to one source: recorded again, it moves
        to the newest place, and recorded under another source, it leaves the first.
        The bytes of a superseded source that had stopped counting toward the byte cap
        count again, as ``path`` keeps them on disk (``superseded_bytes``).
        """
        state = self._state
        superseded = state.superseded_bytes.get(source_id)
        if superseded is not None and not superseded.counted:
            state.tracker.recount(superseded.size)
            superseded.counted = True
        if state.source_of.get(path, source_id) != source_id:
            self._forget_source_path(path)
        paths = state.source_paths.setdefault(source_id, {})
        paths.pop(path, None)
        paths[path] = os.fspath(path)
        state.source_of[path] = source_id
        state.forgotten_source.pop(path, None)
        try:
            st = os.lstat(long_path(path))
        except OSError:
            st = None
        if st is not None and st.st_ino:
            state.source_identity[path] = (st.st_dev, st.st_ino)
        else:
            state.source_identity.pop(path, None)

    def _drop_replaced_source_paths(self, source_id: int) -> None:
        """Forget the newest paths of ``source_id`` whose file a later member replaced
        without ``_forget_source_path`` seeing it: under another spelling of the same
        entry, as ``a`` replaces ``A`` on a case-insensitive filesystem. Such a path now
        holds another member's bytes, or a directory.

        Walks newest first, the order ``_place_link`` tries, and stops at the first path
        that still holds the recorded file: a fan-out of n links to one source checks
        one path per link, not n. A source left with no path takes the route of one not
        on disk. ``_place_link`` checks each older path it reaches the same way."""
        state = self._state
        paths = state.source_paths.get(source_id)
        if not paths:
            return
        stale: list[Path] = []
        for path in reversed(paths):
            if self._source_path_current(path):
                break
            stale.append(path)
        for path in stale:
            self._forget_stale_source_path(path)

    def _forget_stale_source_path(self, path: Path) -> None:
        """Forget ``path`` as a source path once ``_source_path_current`` finds it
        stale. A placeholder made there stays to be filled while its own file is still
        in place: its spelling can stop reaching it (a directory on the way became a
        file) with the file left where it was made. One replaced under another
        spelling fails ``_is_placeholder_file`` and is not filled."""
        placeholder = self._state.placeholder_at.get(path)
        source_id = self._state.source_of.get(path)
        if source_id is not None:
            # The file may still be on disk where ``path`` no longer leads, so bytes
            # of it that count toward the byte cap go on counting.
            self._state.superseded_bytes.pop(source_id, None)
        self._forget_source_path(path)
        if placeholder is not None and self._is_placeholder_file(placeholder):
            placeholder.live = True

    def _source_path_current(self, path: Path) -> bool:
        """Whether ``path`` is still the regular file ``_record_source_path`` recorded.
        Where the filesystem reports inode 0 a replaced file cannot be told from the
        recorded one, so a regular file there counts as current."""
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        identity = self._state.source_identity.get(path)
        return identity is None or (st.st_dev, st.st_ino) == identity

    def _already_exists(self, dest: Path, member: ArchiveMember) -> ExtractionError:
        """The error ``OverwritePolicy.ERROR`` raises for an entry at ``dest``, from the
        existence check and from a landing that finds the name taken after it."""
        return ExtractionError(
            f"Destination already exists: {display_path(self._shown(dest))}",
            member_name=member.name,
        )

    def _refusal(self, dest: Path, member: ArchiveMember) -> Exception:
        """What a landing raises when ``dest`` was taken after the existence check
        (``_taken_after_check``): ``_NameTakenSince`` under SKIP, which skips the
        member, or else ERROR's clash (under RENAME, for a member that cannot take
        another name there: a SYMLINK, a DIRECTORY, or a FILE or HARDLINK on the
        ``os.replace`` fallback)."""
        if self._overwrite is OverwritePolicy.SKIP:
            return _NameTakenSince()
        return self._already_exists(dest, member)

    def _taken_after_check(self, dest: Path, *, atomic: bool) -> bool:
        """Whether, under any ``OverwritePolicy`` but REPLACE, ``dest`` is now taken
        by something that was not there at the existence check: another writer into the
        same folder, such as a second extraction. Asked by every landing whose creation
        refuses a taken name: the ``os.replace`` of a FILE or HARDLINK (``atomic``), and
        the ``os.symlink`` of a SYMLINK and the ``os.makedirs`` of a DIRECTORY.

        Under ERROR, SKIP and RENAME the check lets a member through only to a free name
        (RENAME's resolved one), to a copy this run parked (``_park_earlier_copies``),
        or, for a DIRECTORY member, to an existing directory. An atomic landing replaces
        a parked copy where it stands, so that copy does not count (``_occupied``); the
        other landings removed it in ``_prepare_destination``.
        ``os.makedirs(exist_ok=True)`` never raises for an existing directory, so a
        ``FileExistsError`` there means a non-directory. So anything a landing is
        refused over appeared after the check. Under REPLACE a landing that fails this
        way is not handled: its error goes out as it is. (RENAME's FILE and HARDLINK
        landings take another name instead, in ``_land_on_free_name``.)"""
        if self._overwrite is OverwritePolicy.REPLACE:
            return False
        return self._occupied(dest) if atomic else os.path.lexists(long_path(dest))

    def _swap_into_place(
        self, tmp: Path, dest: Path, member: ArchiveMember, *, fresh: bool = False
    ) -> Path:
        """Move the staged temp ``tmp`` onto ``dest``, the last step of every atomic
        write (``_write_file_atomic``, ``_land_staged``, ``_place_link``), and return
        the name it landed on. How depends on the policy: under ERROR, SKIP and RENAME,
        a ``dest`` the existence check found free lands with ``_land_on_free_name``,
        which does not replace a name taken since. Every other landing uses
        ``os.replace``: REPLACE, a copy this run parked, and the ``_land_on_free_name``
        fallback on a filesystem without hard links. Only RENAME can land elsewhere
        than ``dest``.

        On the ``os.replace`` routes, POSIX ``rename(2)`` does nothing, and reports
        success, when ``tmp`` and ``dest`` are already names of the same file. That
        happens when ``_place_link`` links a file onto another of its own names (a hard
        link listed twice, or one REPLACE routes onto a link to the same file). ``dest``
        then already names the right file, so only the temp name is left, and it is
        removed here. After a real rename the temp name is gone and the unlink finds
        nothing. The unlink covers Windows either way. ``fresh`` says ``tmp`` is a file
        this write created, which no other name can share, so on POSIX the rename always
        takes the temp name and the unlink is skipped. (``_land_on_free_name`` removes
        its temp name itself and does not consult ``fresh``.)

        Any error from the unlink is ignored: ``os.replace`` has already put the member
        in place, and a temp name left behind is a stray the docs call safe to delete,
        not a failed write. The unlink stays inside the ``_readonly_cleared`` block. On
        Windows that block's exit puts the read-only attribute back on the other names of
        ``dest``'s file, and in the same-file case the temp is one of them, so an unlink
        after the block would fail.

        Under ERROR and SKIP, an ``os.replace`` refused onto an entry that appeared
        after the existence check is the clash that check reports (``_taken_after_check``,
        ``_refusal``). This route reaches it on POSIX after the hard-link landing failed
        for another reason, in a sticky directory where someone else owns the entry;
        elsewhere POSIX ``os.replace`` replaces the entry, which is why those policies
        land with ``_land_on_free_name`` first."""
        # A close() since the member's data was written: the run stops, and the
        # caller's BaseException cleanup removes the temp, so the member is not placed.
        self._checkpoint()
        with self._readonly_cleared(dest):
            if self._overwrite is not OverwritePolicy.REPLACE and (
                dest not in self._current.parked
            ):
                landed = self._land_on_free_name(tmp, dest, member)
                if landed is not None:
                    return landed
            try:
                self._replace_entry(tmp, dest)
            except PermissionError as exc:
                if not self._taken_after_check(dest, atomic=True):
                    raise
                raise self._refusal(dest, member) from exc
            if fresh and not _WINDOWS:
                return dest
            with contextlib.suppress(OSError):
                os.unlink(long_path(tmp))
            return dest

    def _replace_entry(self, tmp: Path, dest: Path) -> None:
        """``os.replace`` the finished temp ``tmp`` onto ``dest`` and record that the
        old entry is gone, for ``_swap_into_place``.

        Windows will not move a file over a directory symlink or a junction. One that
        this member may replace (under REPLACE, or a copy this run parked) is removed
        here, once ``tmp`` holds the whole new entry, and ``tmp`` renamed into the free
        name: a member that fails while it is read or checked leaves the link."""
        try:
            os.replace(long_path(tmp), long_path(dest))
        except PermissionError:
            if (
                self._overwrite is not OverwritePolicy.REPLACE
                and dest not in self._current.parked
            ):
                raise
            in_the_way = False
            # A name with nothing to look at leaves the move's own error.
            with contextlib.suppress(OSError):
                in_the_way = _is_windows_directory_link(dest, os.lstat(long_path(dest)))
            if not in_the_way:
                raise
        else:
            self._old_entry_gone(dest, _OldEntry.REPLACED)
            return
        os.unlink(long_path(dest))
        self._old_entry_gone(dest, _OldEntry.REMOVED)
        os.rename(long_path(tmp), long_path(dest))

    def _land_on_free_name(
        self, tmp: Path, dest: Path, member: ArchiveMember
    ) -> Path | None:
        """Move ``tmp`` onto ``dest`` only if ``dest`` is still free, when the existence
        check found it free under ERROR, SKIP or RENAME; return the name it landed on,
        or ``None`` to hand the landing back to ``os.replace``.

        Under those policies such a ``dest`` must still be free when the member lands,
        so an entry there now is another writer's (a second extraction into the same
        folder), and is not replaced as ``os.replace`` would on POSIX. ERROR raises its
        clash and SKIP skips the member (``_refusal``). RENAME takes the next free
        ``name (N)`` (``_derive_free_name``, from ``rename_base``) and tries again, up to
        ``_LANDING_ATTEMPTS`` names; the result reports the name it landed on. Each
        attempt only moves or links the finished temp, so nothing is decoded again.

        Windows ``os.rename`` refuses a taken name. POSIX has no rename that refuses
        one in the standard library, so the temp is hard-linked to ``dest`` (``link``
        refuses a taken name; every ``tmp`` here is a regular file this run created, so
        there is nothing to follow) and its temp name removed: about 2 µs more than a
        rename, against hundreds per member. Where the filesystem has no hard links
        (FAT, some network and FUSE mounts) the link fails with another error, and
        ``None`` hands the landing back to ``os.replace``, which does not see such a
        race.

        ``dest`` is never a name of ``tmp``'s own file here: that happens only when a
        member lands on an earlier copy, which the existence check refuses under these
        policies unless this run parked it.
        """
        taken: OSError | None = None
        base = self._current.rename_base or dest
        for _ in range(_LANDING_ATTEMPTS):
            try:
                if _WINDOWS:
                    os.rename(long_path(tmp), long_path(dest))
                    return dest
                os.link(long_path(tmp), long_path(dest))
            except FileExistsError as exc:
                taken = exc
            except OSError as exc:
                if not _WINDOWS:
                    return None
                # Access denied on an entry another writer just made (see
                # ``_swap_into_place``) is the same clash.
                if not (isinstance(exc, PermissionError) and self._occupied(dest)):
                    raise
                taken = exc
            else:
                with contextlib.suppress(OSError):
                    os.unlink(long_path(tmp))
                return dest
            if self._overwrite is not OverwritePolicy.RENAME:
                raise self._refusal(dest, member) from taken
            dest = self._derive_free_name(base, is_dir=False)
        raise ExtractionError(
            f"No free name found for {display_path(self._shown(base))}: other writers "
            f"took {_LANDING_ATTEMPTS} in a row",
            member_name=member.name,
        ) from taken

    def _new_temp_file(self, parent: Path) -> tuple[int, Path]:
        """Create a new ``.archivey-tmp-*`` file in ``parent`` at mode 0o600 and return
        its open fd and its path, the return of ``tempfile.mkstemp``, with its flags
        (``_open_new_file``).

        The names are this run's random token and a counter, rather than ``mkstemp``'s
        random draw per file, which cost a few microseconds a member. So within a run
        the names are predictable. That is safe: the destination is trusted at rest
        (see the threat model), and ``O_EXCL`` / ``O_NOFOLLOW`` refuse a name or a
        symlink planted underneath. On a name that is taken, the next number is tried.
        """
        state = self._state
        for _ in range(_TEMP_ATTEMPTS):
            state.temp_count += 1
            path = parent / f"{_TMP_PREFIX}{state.temp_token}{state.temp_count:x}"
            try:
                return _open_new_file(path, 0o600), path
            except FileExistsError:
                continue
        raise FileExistsError(
            errno.EEXIST, "No usable temporary name found", str(parent)
        )

    @staticmethod
    def _temp_sibling(parent: Path) -> Path:
        """A free ``.archivey-tmp-*`` name in ``parent`` for an atomic swap.

        Unlike ``_new_temp_file`` this does not create the file: ``os.link`` needs a
        name that does *not* exist. The destination is trusted at rest (see the threat
        model), and ``os.link`` / ``os.replace`` fail loudly on a name that appeared
        underneath us, so a uuid4 name is enough."""
        while True:
            candidate = parent / f"{_TMP_PREFIX}{uuid.uuid4().hex}"
            if not os.path.lexists(long_path(candidate)):
                return candidate

    def _defer_directory_metadata(self, path: Path, member: ArchiveMember) -> None:
        """Keep ``member``'s ownership, mode and times for the directory just made at
        ``path`` until the run ends (``_apply_directory_metadata``).

        Applied at once, a stored mode without owner write or search permission
        (``0o555``, ``0o644``) refused every member inside the directory to a non-root
        user, and each entry written inside moved the directory's mtime. GNU tar,
        bsdtar and Python's ``tarfile`` defer them the same way.
        """
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return
        physical = self._physical_path(path)
        depth = len(physical.relative_to(self._state.dest).parts)
        pending = self._state.pending_dirs.setdefault(self._physical_key(path), {})
        # Moved to the end, so where two spellings reach one directory (a case
        # variant), the member written last is applied last.
        pending.pop(physical, None)
        pending[physical] = ((st.st_dev, st.st_ino), depth, member)

    def _drop_pending_dir(self, path: Path) -> None:
        """Drop the deferred metadata of the directory at ``path``, which is being
        removed, under whichever spelling it was written.

        Found by ``_physical_key``, under every policy: the entry at the same physical
        path is dropped, and so is one under a case variant that is gone from disk. A
        casefolded key also covers another directory on a
        case-sensitive filesystem (``X/`` beside ``x/``); that one is still there, and
        keeps its entry."""
        key = self._physical_key(path)
        pending = self._state.pending_dirs.get(key)
        if not pending:
            return
        physical = self._physical_path(path)
        for other in list(pending):
            if other == physical or not os.path.lexists(long_path(other)):
                del pending[other]
        if not pending:
            del self._state.pending_dirs[key]

    def _apply_directory_metadata(self) -> None:
        """Apply the deferred directory metadata (``_defer_directory_metadata``),
        deepest first, so a parent's mode never stops the run from reaching a
        directory inside it. Best-effort, as ``_apply_metadata`` is.

        A directory is changed only when the entry at its path is still the directory
        this run made: a later member may have replaced it, with a symlink to another
        directory for example. Each ``os.rmdir`` this run makes also drops the entry
        recorded at that path, which matters where a filesystem reports inode 0 and
        this check cannot tell two directories apart. Where the platform can, the
        directory is opened without following a symlink and changed through that
        descriptor, so nothing put at the path after the check is changed either.
        Elsewhere (Windows), or when the directory cannot be opened (a umask without
        owner read), the check is an ``lstat`` and the change goes by path.
        """
        pending = self._state.pending_dirs
        # Windows has no ``os.chown`` and takes no descriptor here.
        by_fd = hasattr(os, "chown") and all(
            f in os.supports_fd for f in (os.chmod, os.utime, os.chown)
        )
        flags = os.O_RDONLY
        for extra in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC"):
            flags |= getattr(os, extra, 0)

        def is_ours(st: os.stat_result, identity: tuple[int, int]) -> bool:
            return stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == identity

        entries = [item for by_key in pending.values() for item in by_key.items()]
        for path, (identity, _depth, member) in sorted(
            entries, key=lambda item: item[1][1], reverse=True
        ):
            if by_fd:
                try:
                    fd = os.open(long_path(path), flags)
                except PermissionError:
                    pass
                except OSError:
                    continue
                else:
                    try:
                        if is_ours(os.fstat(fd), identity):
                            self._apply_metadata(fd, member)
                    finally:
                        os.close(fd)
                    continue
            try:
                if is_ours(os.lstat(long_path(path)), identity):
                    self._apply_metadata(path, member)
            except OSError:
                pass
        pending.clear()

    def _effective_mode(self, member: ArchiveMember) -> int | None:
        """The mode to give what ``member`` writes; ``None`` means the creation default.

        The policy transforms fill in a missing mode, but a user filter runs after them
        and may hand back ``mode=None``. STRICT and STANDARD still owe their documented
        default then (file ``0o644``, dir ``0o755``), not whatever the umask leaves.
        Only TRUSTED means "as stored", and a member that stored nothing gets the
        creation default.
        """
        if member.mode is not None or self._policy is ExtractionPolicy.TRUSTED:
            return member.mode
        return 0o755 if member.is_dir else 0o644

    def _apply_metadata(self, path: Path | int, member: ArchiveMember) -> None:
        """Best-effort ownership / mode / mtime / birth time. Failures are swallowed
        (best-effort). The birth time is set where the system allows it
        (:mod:`~archivey.internal.birth_time`: Windows and macOS).
        ``path`` may be an open descriptor, where the platform takes one.

        Ownership goes first: Linux ``chown`` clears setuid/setgid on a non-directory
        even when root calls it, so a ``chmod`` before it would lose exactly the bits
        TRUSTED promises to keep. GNU tar orders the two the same way for this reason.
        """
        target = path if isinstance(path, int) else long_path(path)
        # Ownership only under TRUSTED as root (STRICT/STANDARD never chown). A
        # negative id is skipped (-1 means "leave unchanged" to chown), and one past
        # uid_t raises OverflowError before any syscall: both are archive content.
        if (
            self._policy is ExtractionPolicy.TRUSTED
            and member.uid is not None
            and member.gid is not None
            and member.uid >= 0
            and member.gid >= 0
            and hasattr(os, "geteuid")
            and os.geteuid() == 0
        ):
            try:
                os.chown(target, member.uid, member.gid)
            except (OSError, OverflowError):
                pass
        mode = self._effective_mode(member)
        if mode is not None:
            try:
                os.chmod(target, mode)
            except OSError:
                pass
        if member.modified is not None:
            try:
                ts = member.modified.timestamp()
                os.utime(target, (ts, ts))
            except (OSError, ValueError, OverflowError):
                pass
        # After utime: macOS moves a birth time later than the new mtime back to it.
        if member.created is not None:
            set_birth_time(
                target if isinstance(target, int) else os.fspath(target), member.created
            )

    # --- progress / misc -----------------------------------------------------------

    def _estimate_total_bytes(
        self, all_members: list[ArchiveMember] | None
    ) -> int | None:
        """The progress report's total byte estimate: the sum of the file sizes in the
        free member list, or ``None`` without a list or when a file's size is
        unknown."""
        if all_members is None:
            return None
        if any(m.is_file and m.size is None for m in all_members):
            return None
        return sum(m.size or 0 for m in all_members if m.is_file)

    def _report_progress(
        self, member: ArchiveMember, members_done: int, member_bytes_written: int
    ) -> None:
        """Send ``on_progress`` a report on ``member``, if the caller set it.
        ``members_done`` is the number of members handled so far, and
        ``member_bytes_written`` the bytes written for ``member`` so far."""
        if self._on_progress is None:
            return
        state = self._state
        try:
            with user_callback():
                self._on_progress(
                    ExtractionProgress(
                        member=member,
                        bytes_written=state.tracker.total_bytes,
                        total_bytes_estimated=state.total_estimate,
                        members_done=members_done,
                        members_total=state.members_total,
                        member_bytes_written=member_bytes_written,
                        members_extracted=state.members_extracted,
                        members_blocked=state.members_blocked,
                    )
                )
        except BaseException as exc:
            # The caller's own exception, raised from inside a member's copy loop:
            # it says nothing about the member's data, so it never keeps a partial
            # file (``_keeps_partial``). Recorded here, not on the exception, which
            # may refuse new attributes.
            self._progress_error = exc
            raise
        # A callback is where a caller cancels the run: close() from on_progress
        # stops it here, not at the next read.
        self._checkpoint()

    def _checkpoint(self) -> None:
        """Raise the reader's closed error if ``close()`` has come during the run."""
        checkpoint = self.checkpoint
        if checkpoint is not None:
            checkpoint()

    @staticmethod
    def _close(stream: BinaryIO | None) -> None:
        """Close a member stream once its result is recorded.

        Best-effort: the member's result already stands, and every content verdict fired
        from a read (ADR 0014), so a close failure has no result left to change. An
        interrupt still propagates.
        """
        if stream is not None:
            try:
                stream.close()
            except Exception:  # noqa: BLE001, S110 - teardown hygiene; the result is recorded
                pass
