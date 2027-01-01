"""Universal path-safety checks and policy permission transforms for extraction.

Two independent stages sit in front of every on-disk write (see
``dev-docs/topics/extraction.md``):

* :func:`check_universal` — the non-bypassable path/link/special-file constraints,
  enforced under **every** :class:`ExtractionPolicy` (including ``TRUSTED``). Run on the
  **final** member, after the policy transform and the caller's filter, so a filter can
  rename an unsafe member to a safe one; whatever it returns is checked.
* :func:`reroot_absolute` — under ``STANDARD`` and ``TRUSTED``, an absolute name is
  moved inside the destination by dropping its root, as tar, unzip and 7-Zip do.
  ``STRICT`` does not re-root, so ``check_universal`` refuses the member there.
* the policy transforms in :data:`POLICY_TRANSFORMS` — permission/ownership normalization
  applied to a transient copy of the member, selected by the active policy.

The post-``os.symlink`` re-resolution check (the third defense-in-depth layer) lives in
the coordinator, next to the ``os.symlink`` call it guards.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import string
import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path

from archivey.exceptions import ExtractionError, FilterRejectionError
from archivey.internal.long_paths import long_path, plain
from archivey.internal.naming import BIDI_REORDERING_CONTROLS
from archivey.internal.win32_errors import ERROR_CANT_RESOLVE_FILENAME
from archivey.terminal import quoted
from archivey.types import ArchiveMember, ExtractionPolicy, MemberType

# Split a member name into path components on either separator; a ".." component after
# this split is a traversal attempt regardless of which separator the archive used.
_SEP_SPLIT = re.compile(r"[\\/]")
# The same split, keeping each separator as its own list item, for a rewrite that has to
# put the name back together exactly as it was apart from the segments it changed.
_SEP_KEEP_SPLIT = re.compile(r"([\\/])")


def _map_segments(name: str, fn: Callable[[str], str]) -> str:
    """``name`` with ``fn`` applied to each segment between separators (``/`` or
    ``\\``); the separators are kept exactly as they are."""
    return "".join(
        part if part in ("/", "\\") else fn(part)
        for part in _SEP_KEEP_SPLIT.split(name)
    )


def _has_drive_letter(name: str) -> bool:
    """Whether ``name`` starts with a Windows drive letter: a single ASCII letter
    followed by ``:`` (``C:\\``, ``C:/x``, ``C:foo``).

    ASCII only, on purpose. ``str.isalpha()`` is Unicode-wide and would classify
    ``Ä:foo`` — an ordinary POSIX filename — as a Windows drive path. That would make
    TRUSTED refuse it as an absolute name, and every policy refuse a symlink to it.
    """
    return len(name) >= 2 and name[0] in string.ascii_letters and name[1] == ":"


def _is_absolute(name: str) -> bool:
    """Whether ``name`` is an absolute path: a POSIX root, a UNC share, or a drive letter."""
    if name.startswith(("/", "\\")):
        return True  # POSIX root or UNC / rooted-backslash
    return _has_drive_letter(name)


def _has_windows_root(target: str) -> bool:
    """Whether ``target`` starts with a drive letter (``C:``, ``C:/x``, ``C:x``) or a UNC
    root (two separators, ``//server/share`` or ``\\\\server\\share``).

    A single leading ``\\`` (``\\foo``) is not a Windows root here; see the comment
    in :func:`_check_symlink_target`.
    """
    if target[:1] in ("/", "\\") and target[1:2] in ("/", "\\"):
        return True
    return _has_drive_letter(target)


def is_rooted(name: str) -> bool:
    """Whether ``name`` starts at a filesystem root: a leading ``/`` or ``\\`` (POSIX
    root, UNC share) or a drive letter followed by a separator (``C:/``, ``C:\\``).

    A drive-relative ``C:x`` is not rooted, on purpose: it is also an ordinary POSIX
    name (``a:b``), so it has no root to drop, and rewriting it to ``x`` would put the
    member where another member named ``x`` belongs. Extraction refuses it.
    """
    if name[:1] in ("/", "\\"):
        return True
    return _is_absolute(name) and name[2:3] in ("/", "\\")


def strip_absolute_root(name: str) -> str:
    """``name`` with its root removed: every leading ``/`` and ``\\`` and a drive letter
    followed by a separator, repeatedly, so ``C:\\x``, ``//host/share/x`` and ``/C:/x``
    all lose their whole root. A name that is nothing but a root becomes ``"."``. A name
    that is not rooted (see :func:`is_rooted`), ``C:x`` included, is returned as is.

    ``C:/`` is dropped on every OS, as bsdtar does, so a member extracts to the same
    place wherever it is extracted. GNU tar keeps it as a literal directory on POSIX.
    """
    stripped = name
    while is_rooted(stripped):
        if stripped[:1] in ("/", "\\"):
            stripped = stripped.lstrip("/\\")
        else:  # a drive letter and its separator; the next pass strips the separator
            stripped = stripped[2:]
    return stripped or "."


def reroot_absolute(member: ArchiveMember) -> ArchiveMember:
    """Move an absolute ``member`` inside the destination by dropping its root.

    ``/etc/x`` extracts as ``etc/x``, which is what GNU tar, bsdtar, unzip, 7-Zip and
    Python's ``tarfile`` ``data`` filter all do. Only the root goes: a ``..`` component
    is left in place for :func:`check_universal` to refuse.

    Link targets are left as stored. A symlink's target is a filesystem path, and an
    absolute one is refused as an escape. A hardlink's target is a member name:
    extraction links to the member it names, which is re-rooted on its own turn
    (``tar -P`` stores ``/a`` and a hardlink naming ``/a``), and the target string
    never becomes a path. A caller filter therefore sees the target as stored.

    Only a rooted name is re-rooted (:func:`is_rooted`); a drive-relative ``C:x`` is
    left for :func:`check_universal` to refuse.

    Returns ``member`` itself when there is nothing to change.
    """
    if not is_rooted(member.name):
        return member
    return member.replace(name=strip_absolute_root(member.name))


def _within(path: Path, root: Path) -> bool:
    return path.is_relative_to(root)


def resolve_or_raise_on_loop(path: Path) -> Path:
    """``path`` with every symlink on the way followed, raising ``OSError`` when that
    cannot be done exactly: ``ELOOP`` for a symlink loop, on every Python version, and
    the error itself when a component exists but cannot be looked at.

    A missing component is kept as a name, as ``os.path.realpath`` does, and so is a
    component under a file (``ENOTDIR``), which no path lookup can go through either.
    Any other error is raised, because ``realpath`` would keep that component as a
    name too and carry on with the rest of the path, while the kernel may still follow
    it. ``ENAMETOOLONG`` is the one that matters: a chain of links whose expansion is
    longer than ``PATH_MAX`` cannot be looked up as one string, but the kernel follows
    it one link at a time, so a check that kept the long name would see a path inside
    the destination where the kernel goes outside (CVE-2025-4517 in ``tarfile``).
    Python's own fix, ``realpath(strict=ALLOW_MISSING)``, is missing from older
    patch releases and also raises for ``ENOTDIR``, so the walk is done here on POSIX.

    On Windows ``Path.resolve()`` is used, as the platform resolves links itself:
    before Python 3.13 it raised ``RuntimeError`` on a loop, from 3.13 it returns a
    path that still contains the looping link. The ``RuntimeError`` is turned into an
    ``OSError`` and a ``stat`` finds the loop on 3.13+. Windows reports a loop as
    ``ERROR_CANT_RESOLVE_FILENAME``, which Python maps to ``EINVAL``, so it is raised
    as ``ELOOP``, with the platform's own error on the chain as ``__cause__``. A path
    past ``MAX_PATH`` is resolved in the extended form (``long_paths``), so a link
    deep in the tree is followed as it is for a short path, and the result is given
    without the prefix, for comparison with a plain root.

    Either way the error names ``path``, and callers catch ``OSError`` alone.
    """
    if os.name == "nt":
        return _resolve_with_pathlib(path)
    # Joined with the working directory, not ``os.path.abspath``, which would drop a
    # ``name/..`` pair before ``name`` is looked at.
    return Path(_realpath_posix(os.path.join(os.getcwd(), path), str(path)))


def parent_resolves_within_root(root: Path, rel: str) -> bool:
    """Whether ``(root / rel).parent`` resolves to ``root`` or a path inside it, for a
    ``root`` that is already resolved and a relative ``rel``. Raises ``OSError`` as
    :func:`resolve_or_raise_on_loop` does.

    ``root`` is the result of an earlier resolution, so it holds no symlink and its
    components need no look-up: on POSIX the walk starts at ``root`` and looks only at
    the components of ``rel``. A link among them is followed as the full resolution
    follows it, out of ``root`` too. The extraction coordinator resolves its
    destination once per run and checks every member's parent with this, rather than
    walking from ``/`` again for each member. It trusts the destination's own
    ancestors to stay as they are for the run, as the threat model does. The walk
    gives a normalized string, so a string prefix compares as ``is_relative_to`` does.
    """
    if os.name == "nt":
        return _within(_resolve_with_pathlib((root / rel).parent), root)
    start = str(root)
    # The parent as pathlib takes it: empty and "." parts dropped first, so the
    # parent of "a/." is the root, not "a".
    parts = [part for part in rel.split("/") if part not in ("", ".")]
    try:
        resolved = _realpath_posix("/".join(parts[:-1]), "", start=start)
    except OSError as exc:
        # Named as the full resolution names it; built only here, as it costs Paths.
        raise OSError(exc.errno, exc.strerror, str((root / rel).parent)) from (
            exc.__cause__
        )
    # ``_realpath_posix`` strips the root's trailing "/" too, so "/" gives "".
    prefix = start.rstrip("/")
    return resolved == start or resolved.startswith(prefix + "/")


# Links followed in one resolution before it counts as a loop: Linux's own limit
# (``MAXSYMLINKS``), so a chain the kernel follows is followed here too. The dry run's
# ``_MAX_LINK_HOPS`` and the CLI hoist's walk use the same bound for the same reason;
# ``link_watch._MAX_FOLLOWS`` is 64 on purpose, as a walk that records dependencies must
# go past every kernel's limit.
_MAX_LINK_FOLLOWS = 40


def resolve_as_replaced(
    path: Path, replaced: Callable[[str, os.stat_result], bool], target: str
) -> Path:
    """:func:`resolve_or_raise_on_loop` of ``path`` as it will resolve once a symlink
    to ``target`` replaces the entry that ``replaced`` names: each name the walk looks
    at whose ``lstat`` ``replaced`` accepts is followed as that symlink, whatever it is
    now. POSIX only: Windows resolves links itself, so its walk cannot be changed."""
    return Path(
        _realpath_posix(
            os.path.join(os.getcwd(), path),
            str(path),
            replaced=replaced,
            replacement=target,
        )
    )


def resolves_through_itself(path: Path) -> bool:
    """Whether the way ``path`` is spelled passes through an entry inside the
    directory it resolves to: ``out/L/..`` where ``out/L`` is a directory or a link to
    one in ``out``, ``out/L`` where that is a link to ``out``, or a symlink to either.
    Such a spelling names another directory once that entry is replaced. An entry that
    does not exist counts too.

    While ``path`` does not exist, a missing folder on the way that will not hold it
    counts as ``path`` itself, as nothing can tell yet whether it is the same directory
    (``OUT/a/../../out`` on a case-insensitive volume). So ``new/q/../../out`` can be
    True now and False once both exist: a caller that creates ``path`` asks first.

    Raises ``OSError`` as :func:`resolve_or_raise_on_loop` does.
    """
    passed: list[str] = []
    if os.name == "nt":
        root = os.fspath(_resolve_with_pathlib(path))
        passed = _names_passed_on_windows(path)
    else:
        root = _realpath_posix(os.path.join(os.getcwd(), path), str(path), seen=passed)
    prefix = os.path.normcase(os.path.join(root, ""))
    if any(os.path.normcase(name).startswith(prefix) for name in passed):
        return True
    # One directory can have two spellings that no text rule sees as one: ``OUT`` and
    # ``out`` on a case-insensitive volume, or a bind mount. So it is asked by identity.
    folders: set[str] = set()
    for name in passed:
        folder = os.path.dirname(name)
        while folder not in folders:  # each folder once, however deep the path is
            folders.add(folder)
            folder = os.path.dirname(folder)
    identity = _directory_identity(root)
    if identity is not None:
        return any(_directory_identity(folder) == identity for folder in folders)
    # The directory is still to be created, so nothing can tell yet whether another
    # missing folder on the way is the same one (``OUT/a/../../out``). It counts as the
    # same, unless it is a folder that will hold the directory.
    return any(
        not prefix.startswith(os.path.normcase(os.path.join(folder, "")))
        and _directory_identity(folder) is None
        for folder in folders
    )


def _directory_identity(path: str) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of the directory at ``path``, or ``None`` where it cannot be
    read or the filesystem has no inode numbers."""
    try:
        st = os.stat(long_path(path))
    except (OSError, ValueError):
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None


def _names_passed_on_windows(path: Path) -> list[str]:
    """Each entry that resolving ``path`` passes through, those inside a link's target
    included, with the directory that holds it resolved. A ``name/..`` is dropped by
    text first, from a target too, as Windows does. ``path`` is known to resolve."""
    passed: dict[str, None] = {}
    follow = [os.path.abspath(path)]
    while follow:
        spelled = Path(follow.pop())
        for name in (spelled, *spelled.parents):
            if not name.name:
                continue
            folder = _resolve_with_pathlib(name.parent)
            entry = os.path.join(folder, name.name)
            if entry in passed:
                continue
            passed[entry] = None
            try:
                target = plain(os.readlink(long_path(entry)))
            except (OSError, ValueError):
                continue  # not a link, or missing
            follow.append(os.path.abspath(os.path.join(folder, target)))
    return list(passed)


def _realpath_posix(
    path: str,
    asked: str,
    *,
    start: str = "",
    replaced: Callable[[str, os.stat_result], bool] | None = None,
    replacement: str = "",
    seen: list[str] | None = None,
) -> str:
    """``os.path.realpath(path)`` that raises instead of guessing (see
    :func:`resolve_or_raise_on_loop`). ``path`` is absolute; ``asked`` is the path
    the caller passed, for the error. With ``start``, an absolute path already
    resolved, ``path`` is relative to it and the walk begins there. With
    ``replaced``, a name it accepts is a symlink to ``replacement``
    (:func:`resolve_as_replaced`). ``seen`` gets each name the walk looks at, missing
    ones included."""
    rest = path.split("/")[::-1]
    resolved = start.rstrip("/")
    follows = 0
    while rest:
        name = rest.pop()
        if name in ("", "."):
            continue
        if name == "..":
            resolved = resolved[: resolved.rfind("/")]
            continue
        candidate = f"{resolved}/{name}"
        if seen is not None:
            seen.append(candidate)
        try:
            # Every filesystem call under the destination goes through ``long_path``
            # (identity on POSIX; ``test_filesystem_calls_take_the_long_path_form``
            # checks the routing). Safe here because no candidate holds a ``..``.
            st = os.lstat(long_path(candidate))
        except (FileNotFoundError, NotADirectoryError):
            resolved = candidate
            continue
        except OSError as exc:
            raise OSError(exc.errno, exc.strerror, asked) from exc
        swapped = replaced is not None and replaced(candidate, st)
        if not swapped and not stat.S_ISLNK(st.st_mode):
            resolved = candidate
            continue
        follows += 1
        if follows > _MAX_LINK_FOLLOWS:
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), asked)
        if swapped:
            target = replacement
        else:
            try:
                target = os.readlink(long_path(candidate))
            except OSError as exc:
                raise OSError(exc.errno, exc.strerror, asked) from exc
        if target.startswith("/"):
            resolved = ""
        rest.extend(target.split("/")[::-1])
    return resolved or "/"


def _resolve_with_pathlib(path: Path) -> Path:
    """The Windows half of :func:`resolve_or_raise_on_loop`."""
    try:
        resolved = Path(plain(os.fspath(Path(long_path(path)).resolve())))
    except RuntimeError as exc:
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path)) from exc
    try:
        Path(long_path(resolved)).stat()
    except OSError as exc:
        if exc.errno == errno.ELOOP or (
            getattr(exc, "winerror", None) == ERROR_CANT_RESOLVE_FILENAME
        ):
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path)) from exc
    return resolved


SYMLINK_ESCAPES = "Symlink target escapes destination"
SYMLINK_LOOPS = "Symlink target is part of a symlink loop"


def is_rooted_link_target(target: str) -> bool:
    """Whether a SYMLINK's stored ``target`` starts at the filesystem root (``/``).

    Under ``TRUSTED`` such a link is written as stored, wherever it points, as GNU
    tar, cpio and unsquashfs write it: a root filesystem or an initramfs image holds
    hundreds (``usr/bin/pwsh -> /opt/microsoft/powershell/7/pwsh``). A drive or UNC
    target never gets here (refused on every OS), and neither does a single-``\\``
    target, which is a relative name on POSIX.
    """
    return target.startswith("/")


def link_resolution_problem(path: Path, root: Path) -> str | None:
    """Why ``path`` does not resolve to a place inside ``root``, or ``None`` when it
    does: ``SYMLINK_LOOPS`` for a loop on the way, else ``SYMLINK_ESCAPES``. A path
    that cannot be resolved for another reason counts as an escape, as it does in the
    check after a link is created. Both are refused the same way; only the message
    differs. A loop cannot be resolved at all, so there is no inside or outside to
    compare: the loop message wins even when the target might have led outside."""
    try:
        resolved = resolve_or_raise_on_loop(path)
    except OSError as exc:
        return SYMLINK_LOOPS if exc.errno == errno.ELOOP else SYMLINK_ESCAPES
    return None if _within(resolved, root) else SYMLINK_ESCAPES


def _check_path_string(
    value: str, *, member_name: str, what: str, link_target: str | None = None
) -> None:
    """Refuse a string that cannot name a filesystem path: a NUL, which the OS
    truncates on, or a character the platform filesystem encoding cannot represent.
    ``what`` is ``"member name"`` or ``"link target"``, for the message."""
    if "\x00" in value:
        raise FilterRejectionError(
            f"Null byte in {what}", member_name=member_name, link_target=link_target
        )
    try:
        os.fsencode(value)
    except UnicodeEncodeError as exc:
        raise FilterRejectionError(
            f"{what.capitalize()} cannot be encoded for the filesystem",
            member_name=member_name,
            link_target=link_target,
        ) from exc


def _reject_bidi_override(value: str, *, member_name: str, what: str) -> None:
    """Refuse a bidi override/isolate in a string that is about to become a path.

    Only the *reordering* controls (U+202A–202E, U+2066–2069): they open a span and
    reorder the surrounding text, which is what makes ``evil<RLO>gnp.exe`` display as a
    ``.png``. The three directional marks are deliberately absent from
    ``BIDI_REORDERING_CONTROLS`` — they reorder nothing and occur in legitimate Arabic
    and Hebrew filenames. Listing still presents either kind as stored, with
    ``MEMBER_NAME_BIDI_CONTROL``; this is only about writing one to a filesystem a
    person will read back.

    ASCII cannot contain them — skip the scan on the common path.
    """
    if value.isascii():
        return
    found = [char for char in value if char in BIDI_REORDERING_CONTROLS]
    if not found:
        return
    spelled = ", ".join(f"U+{ord(char):04X}" for char in found)
    raise FilterRejectionError(
        f"Bidirectional override ({spelled}) in {what}: {quoted(value)}. It would display "
        f"as a different name than it is; extract it under a name you choose.",
        member_name=member_name,
    )


# A lone surrogate that is not a surrogateescape byte (U+DC80-U+DCFF). A 7z name holds
# UTF-16 code units and keeps one when its partner is missing (``surrogatepass``).
_LONE_SURROGATE = re.compile("[\ud800-\udc7f\udd00-\udfff]")


def _surrogate_as_bytes(match: re.Match[str]) -> str:
    return (
        match.group()
        .encode("utf-8", "surrogatepass")
        .decode("utf-8", "surrogateescape")
    )


def _lone_surrogates_as_bytes(text: str) -> str:
    """``text`` with each lone surrogate outside U+DC80-U+DCFF as its UTF-8 bytes.

    U+D800 becomes ``ed a0 80`` (``surrogatepass``), returned as surrogateescape
    characters, so ``os.fsencode`` gives exactly those bytes and the O7 escape sees
    three undecodable bytes. U+DC80-U+DCFF is left alone: in a ``str`` it already
    means one undecodable byte, for every format.
    """
    if _LONE_SURROGATE.search(text) is None:
        return text
    return _LONE_SURROGATE.sub(_surrogate_as_bytes, text)


def disk_spelling(text: str) -> str:
    """``text`` as ``os`` calls need it to write the name 7-Zip writes.

    On POSIX, each lone surrogate outside the surrogateescape range becomes its UTF-8
    form (:func:`_lone_surrogates_as_bytes`): U+D800 becomes the bytes ``ed a0 80``,
    which is what 7-Zip 23.01 writes on Linux. Without this, ``os.fsencode`` raises
    ``UnicodeEncodeError``. Under ``STRICT`` and ``STANDARD`` the name policy has
    already escaped such a name, so this changes a member name only under
    ``TRUSTED``; it changes a link target under every policy. A link to a member whose
    name the policy escaped therefore dangles, as it does for undecodable bytes.

    U+DC80-U+DCFF is left alone: in a ``str`` it means one undecodable byte, for every
    format, and ``os.fsencode`` writes that byte. A 7z name with a lone unit in that
    range is therefore written as the byte, not as 7-Zip's three-byte form.

    On Windows the text is returned unchanged: the filesystem takes the code units.
    """
    if sys.platform == "win32":
        return text
    return _lone_surrogates_as_bytes(text)


# A module attribute, so a test can take the Windows path on POSIX.
_TRIMS_NAMES = sys.platform == "win32"

# A trailing run of dots and spaces on a segment, where the segment has other
# characters: what Win32 drops when it creates or opens a name.
_TRIMMED_TAIL = re.compile(r"(?<=[^./\\ ])[. ]+(?=[/\\]|$)")


def trimmed_as_win32(name: str) -> str:
    """``name`` as Win32 writes it: a trailing dot or space dropped from each segment
    that has other characters (``notes. `` is written as ``notes``). A segment of
    only dots and spaces keeps its spelling, as ``RunPaths.physical_key`` does."""
    if not name.endswith((".", " ")) and not re.search(r"[. ][/\\]", name):
        return name
    return _TRIMMED_TAIL.sub("", name)


def trimmed_on_windows(name: str) -> str:
    """``name`` as :func:`disk_spelled` writes a name: :func:`trimmed_as_win32` on
    Windows, as given elsewhere."""
    return trimmed_as_win32(name) if _TRIMS_NAMES else name


def disk_spelled(member: ArchiveMember) -> ArchiveMember:
    """``member`` with its name and link target in :func:`disk_spelling`.

    The same member when nothing changes. The extraction coordinator gives this to
    the path checks and to the write, but not to the name policy: the policy escapes a
    lone surrogate itself, the same way on every OS, and the disk spelling differs
    between POSIX and Windows.

    On Windows the name is also :func:`trimmed_as_win32`: Win32 drops a trailing dot
    or space when it writes the file, so the path the run records, checks and reports
    is the one the disk holds (``notes.`` lands as ``notes``, and its result says so).
    ``STRICT`` has already rewritten such a name; under ``STANDARD`` and ``TRUSTED``
    this is the only place it changes. A symlink's target is trimmed the same way:
    the kernel follows a link on the NT path, which keeps the dot, so ``l -> notes.``
    would name a file the disk does not hold. A hard link's target is a member name,
    found by the member, not by path, and is left alone.
    """
    name = disk_spelling(member.name)
    target = member.link_target
    disk_target = disk_spelling(target) if target is not None else None
    if _TRIMS_NAMES:
        name = trimmed_as_win32(name)
        if disk_target is not None and member.type == MemberType.SYMLINK:
            disk_target = trimmed_as_win32(disk_target)
    if name == member.name and disk_target == target:
        return member
    return member.replace(name=name, link_target=disk_target)


# A relative name of ASCII letters, digits and a few signs that every system takes as
# they are, with no segment that is empty, ends in a dot or a space, or is a Windows
# device name. ``test_plain_names_pass_every_check_unchanged`` ties it to the checks.
_PLAIN_FILE_NAME = re.compile(
    r"(?:(?!(?:aux|con|nul|prn|com[1-9]|lpt[1-9]) *(?:[./]|\Z))"
    r"[A-Za-z0-9_@+=,()\[\]{}#!&;.-][A-Za-z0-9_@+=,()\[\]{}#!&; .-]*"
    r"(?<![. ])(?:/(?=.)|\Z))+\Z",
    re.ASCII | re.IGNORECASE,
)


def is_plain_file_name(name: str) -> bool:
    """Whether a FILE member named ``name`` needs none of the name steps of an
    extraction under ``STRICT`` or ``STANDARD``: :func:`reroot_absolute`,
    :func:`disk_spelled`, :func:`check_name_shape` and :func:`apply_name_policy` would
    each pass it unchanged, on every system. ``False`` says nothing: the steps decide.
    What the name leads through on disk is still to be checked."""
    return _PLAIN_FILE_NAME.match(name) is not None


def is_extractable_file_name(name: str) -> bool:
    """Whether a FILE member named ``name`` is one path component, for either separator,
    that every extraction policy writes, on every system: nothing the strictest one
    refuses, and no longer than most file systems take (255 bytes). For a name that
    has a safe one to replace it, so a doubtful name is not worth keeping."""
    if any(char in "/\\\0" or char in _WINDOWS_INVALID_CHARS for char in name):
        # ``TRUSTED`` does not escape the characters Windows refuses.
        return False
    if not name.strip(_DOT_SPACE):
        return False
    try:
        apply_name_policy(
            ArchiveMember(type=MemberType.FILE, name=name), ExtractionPolicy.STRICT
        )
    except FilterRejectionError:
        return False
    return len(name.encode("utf-8")) <= 255


def _names_root(name: str) -> bool:
    """Whether ``name``, which has no ``..`` segment, is the destination itself: empty,
    or nothing but ``.`` segments. Split at ``\\`` only where it is a separator, unlike
    ``..``: ``TRUSTED`` on POSIX writes ``.\\.`` as a file of that name. ``STANDARD``
    writes a ``\\`` as ``/``, so its caller checks the rewritten name again. On Windows a
    segment of only dots and spaces adds nothing either, as Win32 trims it: ``out\\...``
    is ``out``."""
    if _BACKSLASH_SEPARATES:
        name = name.replace("\\", "/")
    return all(
        segment in ("", ".") or (_TRIMS_NAMES and not segment.strip(". "))
        for segment in name.split("/")
    )


def check_name_shape(member: ArchiveMember) -> None:
    """The checks of :func:`check_universal` that need no destination.

    The member's name as a string (a NUL, a name the filesystem encoding cannot hold),
    an absolute name, a ``..`` segment, a name that is the root itself, and a special
    file. Raises :class:`FilterRejectionError` on the first. :func:`check_universal`
    runs these first; the ``archivey://`` file system's tree runs them alone, as it
    has no destination (:func:`extraction_view`).
    """
    name = member.name

    # (1) String checks on member.name. Names are faithful (meaning-preserving
    # normalization keeps a leading "/" and every ".."), so the danger is visible directly
    # on member.name — no separate raw_name inspection is needed. Any ".." component is
    # rejected (escaping and internal alike): a well-formed archive has no reason to carry
    # one. An absolute name reaching here was not re-rooted: STRICT, or a filter that
    # returned one (see reroot_absolute).
    # A name the platform filesystem encoding cannot represent can never be
    # materialized under dest, and it would otherwise crash ``_resolve_parent_within``
    # with a raw UnicodeEncodeError. The extraction coordinator passes the member
    # through ``disk_spelled`` first, so a lone surrogate reaches here as bytes on
    # POSIX; a caller of this function that does not still gets a rejection.
    # (Windows' surrogatepass encoding represents lone surrogates.)
    _check_path_string(name, member_name=name, what="member name")
    if _is_absolute(name):
        raise FilterRejectionError("Absolute path not allowed", member_name=name)
    if ".." in _SEP_SPLIT.split(name):
        raise FilterRejectionError(
            "Path traversal ('..') in member name", member_name=name
        )

    if member.type != MemberType.DIRECTORY and _names_root(name):
        raise FilterRejectionError(
            "Member name refers to the extraction root",
            member_name=name,
        )

    if member.type == MemberType.OTHER:
        raise FilterRejectionError(
            "Special file (device/FIFO/socket) not allowed",
            member_name=name,
        )


def check_universal(
    member: ArchiveMember,
    dest: Path,
    *,
    link_target_on_disk: Callable[[str], str] | None = None,
    show_os_error: Callable[[OSError], None] | None = None,
    dest_resolved: bool = False,
    rooted_link_targets: bool = False,
) -> None:
    """Enforce the non-bypassable universal path-safety constraints on ``member``.

    ``dest`` is the extraction root. Raises :class:`FilterRejectionError` on the first
    violation (an escaping path, an escaping symlink, a special file); returns ``None``
    when the member is safe to extract. Raises :class:`ExtractionError` when the member's
    parent directory cannot be resolved in the destination (a symlink loop already on
    disk): that is a failure, not a block. Applied to the member about to be written, after
    the policy transform and any caller filter, regardless of the active policy.

    ``link_target_on_disk`` is given by a dry run only. It maps a link target to the
    one the link is created with in the scratch tree, so an absolute target is checked
    where it points there.

    ``show_os_error``, when given, points an ``OSError``'s file names at the paths the
    caller sees, in place, before the error's text goes into a message. It expects
    the error's file names to be built from the ``dest`` given here, which the
    coordinator has already resolved. The coordinator gives it: it removes the
    long-path prefix, and under a dry run it names dest, not the scratch directory.

    ``dest_resolved`` says that ``dest`` is already resolved
    (:func:`resolve_or_raise_on_loop`), so it is not resolved again. The coordinator
    resolves its destination once per run and passes it so.

    ``rooted_link_targets`` lets a SYMLINK whose target starts with ``/`` point where
    its target says, inside the destination or not (:func:`is_rooted_link_target`).
    The coordinator passes it under ``TRUSTED`` only. The target's string checks
    still apply, and the member's own path is still checked: the link may lead out,
    but no member is written through it, because a later member's parent must
    resolve inside the destination.

    Everything here meets one of two criteria. Either the *write itself* is dangerous
    or impossible — escaping the destination, a NUL the OS truncates on, a device
    node — or the *outcome would differ by OS*: a symlink target with a Windows drive
    or UNC root escapes on Windows and is an ordinary relative name on POSIX, so it is
    refused everywhere (maintainer ruling, 2026-10-06). A name that is merely
    *deceptive to read* meets neither and is policy-keyed instead; see
    ``apply_name_policy`` and ADR 0017.

    A HARDLINK's target string is not checked here. It names an earlier member of the
    archive, and the link is made to the file that member was written to, so the
    string never becomes a path, and a NUL or an unencodable character in it reaches
    no OS call. The coordinator refuses the link instead when it refuses the member
    the link gets its bytes from (``ExtractionCoordinator._source_refused``).
    """
    check_name_shape(member)
    dest_root = _resolve_parent_within(
        member, dest, show_os_error=show_os_error, dest_resolved=dest_resolved
    )
    target = member.link_target
    if target is not None and member.type == MemberType.SYMLINK:
        _check_symlink_target(
            member,
            target,
            dest_root,
            link_target_on_disk,
            rooted_link_targets=rooted_link_targets,
        )


def _resolve_parent_within(
    member: ArchiveMember,
    dest: Path,
    *,
    show_os_error: Callable[[OSError], None] | None,
    dest_resolved: bool,
) -> Path:
    """Refuse ``member`` when its parent directory resolves outside ``dest``; return
    the resolved ``dest``.

    The parent is resolved, not the full path: the final component may be a
    pre-existing (possibly hostile) symlink that the OverwritePolicy will unlink
    rather than follow, so following it here would wrongly reject a REPLACE. Combined
    with the no-".." name check, a parent inside the root guarantees the member lands
    inside the root. A symlinked *parent* that escapes is still caught.
    """
    name = member.name
    rel = name.rstrip("/")
    is_root = rel in ("", ".")  # "" / "." is the root dir member itself
    try:
        dest_root = dest if dest_resolved else resolve_or_raise_on_loop(dest)
        # The root member has no parent to place, so only other members are checked.
        if not is_root and not parent_resolves_within_root(dest_root, rel):
            raise FilterRejectionError(
                "Member resolves outside the destination root",
                member_name=name,
            )
    except OSError as exc:
        # A path in dest or below it that the resolver cannot follow exactly: a symlink
        # loop the destination already had (links this run creates never loop: one that
        # would is removed as an escape), or a component it cannot look at, such as a
        # directory it may not search or a link chain past PATH_MAX
        # (``resolve_or_raise_on_loop``). The member cannot be placed, and that is the
        # destination's state, not a policy decision.
        if show_os_error is not None:
            show_os_error(exc)
        cause = (
            "a symlink loop"
            if exc.errno == errno.ELOOP
            else "a path that cannot be looked up"
        )
        raise ExtractionError(
            f"A path in the destination does not resolve ({cause}): {exc}",
            member_name=name,
        ) from exc
    return dest_root


def _check_symlink_target(
    member: ArchiveMember,
    target: str,
    dest_root: Path,
    link_target_on_disk: Callable[[str], str] | None,
    *,
    rooted_link_targets: bool = False,
) -> None:
    """Refuse symlink ``member``, whose target is ``target``, when the target escapes
    ``dest_root`` (the resolved destination).

    This is the planning-time check; the authoritative one is re-run after the link
    is created, in the coordinator. The target is relative to the link's own
    directory; an absolute target makes the join absolute, so it passes only when it
    names a path inside the destination.
    """
    name = member.name
    # Same string-level guards as for names: a NUL or an unencodable target cannot
    # name a filesystem path, and would crash the resolves below with a raw
    # ValueError / UnicodeEncodeError instead of a typed rejection.
    _check_path_string(target, member_name=name, what="link target", link_target=target)
    # A drive or UNC target leaves the destination on Windows and is a relative
    # name on POSIX. It is refused on every OS so that one archive extracts the
    # same way everywhere (maintainer ruling, 2026-10-06); unrar 7.00 on POSIX
    # refuses the `\??\`-prefixed spellings too.
    if _has_windows_root(target):
        raise FilterRejectionError(
            "Symlink target is a Windows drive or UNC path",
            member_name=name,
            link_target=member.link_target,
        )
    # Named exception: a target rooted by a single `\` (`\foo`) is left alone.
    # Windows resolves it to the drive root and refuses it as an escape, but on
    # POSIX a backslash is an ordinary filename character, so `\foo` is a
    # legitimate relative link there. Refusing it would block an archive that is
    # valid on POSIX, and ADR 0013 rules that extracting beats refusing. Only
    # TRUSTED keeps that `\` literal: STRICT and STANDARD write a TAR `\` as `/`,
    # so `link_target_on_disk` below turns `\foo` into `/foo`, an escape.
    if rooted_link_targets and is_rooted_link_target(target):
        return
    if link_target_on_disk is not None:
        target = link_target_on_disk(target)
    problem = link_resolution_problem((dest_root / name).parent / target, dest_root)
    if problem is not None:
        raise FilterRejectionError(
            problem,
            member_name=name,
            link_target=member.link_target,
        )


# --- Policy permission transforms (applied to a transient copy) ---------------------

_HIGH_BITS = 0o7000  # setuid | setgid | sticky


def _carries_file_mode(member: ArchiveMember) -> bool:
    """Whether ``member``'s mode can end up on a regular file the extraction writes."""
    return member.type in (MemberType.FILE, MemberType.HARDLINK)


def file_mode(mode: int | None, policy: ExtractionPolicy) -> int | None:
    """The mode ``policy`` gives a file that is stored with ``mode``; ``None`` leaves
    it to the system. Applied twice it changes nothing more."""
    if policy is ExtractionPolicy.TRUSTED:
        return mode
    if mode is None:
        return 0o644
    if policy is ExtractionPolicy.STANDARD:
        return mode & ~_HIGH_BITS
    return mode & 0o755 if mode & 0o100 else mode & 0o644


def transform_strict(member: ArchiveMember) -> ArchiveMember:
    """STRICT: drop ownership, strip high bits and group/other write.

    A file's stored mode is *masked* with ``0o755``, never raised to it: ``0o660``
    (``umask 007``, a group-shared file) becomes ``0o640``, not ``0o644``. The policy
    that distrusts the archive must not be the one that opens a file up to other users.
    When the owner has an execute bit, the stored execute bits are kept, as GNU tar,
    unzip, 7-Zip, unar and ``tarfile``'s ``data`` filter keep them: a script extracted
    from a release tarball must still run. Setuid, setgid and sticky are stripped
    (both masks, ``0o755`` and ``0o644``, clear them). As in the ``data`` filter, and
    unlike the other four tools, a file whose owner has no execute bit loses the
    group and other execute bits too, so ``0o011`` is written ``0o000``. The filter's
    other step, adding owner read and write, is left out: it would widen the mode.

    A hardlink's mode is treated as a file's: a link materialized as a copy (the source
    was not selected, or it sits on another device) is written with it.

    A directory keeps its stored group and other bits, masked with ``0o055`` and never
    raised: a private ``0o700`` directory stays private. Its execute bits are search
    permission, so they are kept whatever the owner's is. The owner's three bits are
    always set, the one place this policy adds a permission. They open the directory
    to nobody but the user who extracts, and without them a directory stored
    ``0o644`` (what a hand-made ``tarfile.TarInfo`` carries) would shut that user out
    of the files in it, and one stored ``0o555`` could not be extracted into a second
    time or deleted. A directory that stores no mode gets ``0o755``.
    """
    new: dict[str, object] = {
        "uid": None,
        "gid": None,
        "uname": None,
        "gname": None,
    }
    if member.is_dir:
        new["mode"] = 0o755 if member.mode is None else (member.mode & 0o055) | 0o700
    elif _carries_file_mode(member):
        new["mode"] = file_mode(member.mode, ExtractionPolicy.STRICT)
    return member.replace(**new)


def transform_standard(member: ArchiveMember) -> ArchiveMember:
    """STANDARD: strip setuid/setgid/sticky, keep execute and ownership.

    Hardlinks are treated as files, for the reason given on ``transform_strict``.
    """
    new: dict[str, object] = {}
    if member.is_dir:
        new["mode"] = 0o755 if member.mode is None else (member.mode & ~_HIGH_BITS)
    elif _carries_file_mode(member):
        new["mode"] = file_mode(member.mode, ExtractionPolicy.STANDARD)
    return member.replace(**new)


def transform_trusted(member: ArchiveMember) -> ArchiveMember:
    """TRUSTED: apply stored metadata as-is (a fresh copy, no changes)."""
    return member.replace()


POLICY_TRANSFORMS: dict[ExtractionPolicy, Callable[[ArchiveMember], ArchiveMember]] = {
    ExtractionPolicy.STRICT: transform_strict,
    ExtractionPolicy.STANDARD: transform_standard,
    ExtractionPolicy.TRUSTED: transform_trusted,
}


def policy_transform(
    member: ArchiveMember, policy: ExtractionPolicy
) -> tuple[ArchiveMember, str | None]:
    """The policy's transform of ``member``, then the re-root of an absolute name
    under ``STANDARD`` and ``TRUSTED``: the first step of every name extraction
    writes.

    Returns the transformed copy and the name before the re-root, or ``None`` when no
    re-root changed it. ``extract_all`` runs it before the caller's filter; the
    ``archivey://`` file system's tree runs it too (:func:`extraction_view`), so
    both see one name (DR-23a).
    """
    transformed = POLICY_TRANSFORMS[policy](member)
    if policy is ExtractionPolicy.STRICT:
        return transformed, None
    rerooted = reroot_absolute(transformed)
    if rerooted.name == transformed.name:
        return rerooted, None
    return rerooted, transformed.name


def extraction_view(member: ArchiveMember, policy: ExtractionPolicy) -> ArchiveMember:
    """``member`` as ``extract_all(dest, policy=policy)`` writes it, with no filter and
    before anything that depends on ``dest``: its ``name`` is the relative path, in the
    disk spelling, and a symlink keeps the target the policy gives it.

    The steps extraction runs, in its order: :func:`policy_transform`, the
    destination-free checks (:func:`check_name_shape`) on the name that reaches disk,
    :func:`apply_name_policy`, and the checks again on a rewritten name. Raises
    :class:`FilterRejectionError` for a member the policy refuses. What depends on the
    members written before it (a name collision, a link to a refused member) is the
    caller's to decide, as the coordinator does.
    """
    transformed, _ = policy_transform(member, policy)
    check_name_shape(disk_spelled(transformed))
    portable = apply_name_policy(transformed, policy)
    if portable is not transformed:
        check_name_shape(disk_spelled(portable))
    return disk_spelled(portable)


# --- Cross-platform portable-name policy (dev-docs/topics/extraction.md §2) ------------------
#
# These rules are keyed on ``ExtractionPolicy`` and applied to the FINAL member name (after
# the policy permission transform and any user filter). They make destination-name handling
# deterministic on every OS: ``STRICT`` is portable-by-default, ``STANDARD`` is portable but
# not paranoid, ``TRUSTED`` defers to the local OS (no name rejection or rewrite). See
# ``dev-docs/decisions/0013-cross-platform-name-safety-policies.md``.

# Windows reserved device names (case-insensitive, with or without an extension). Matched
# against the first dot-separated component of each path segment — ``NUL`` and ``NUL.txt``
# both mangle on Win32. Win32 also reads the superscript digits ¹²³ as ports
# (``COM¹``), and ``CONIN$``/``CONOUT$`` open the console's input and output.
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{port}{n}" for port in ("COM", "LPT") for n in [*"123456789", *"¹²³"]}
)


# The first three characters of every reserved name, so a path whose upper-cased form
# holds none of them has no reserved segment (the prefilter in
# ``_reject_unsafe_segments``). A literal, so the regex guard can read it;
# ``test_name_policy_prefilters_match_their_constants`` ties it to ``_RESERVED_NAMES``.
_MAY_BE_RESERVED = re.compile("AUX|COM|CON|LPT|NUL|PRN")


def _is_reserved_segment(segment: str) -> bool:
    """Whether ``segment`` names a Windows reserved device: its first dot-separated
    component, stripped of surrounding whitespace the way Win32 strips it."""
    return segment.partition(".")[0].strip().upper() in _RESERVED_NAMES


# Characters Win32 refuses in a file name (WinError 123), besides ``:``, which is
# rejected as an NTFS stream separator, ``\\`` and ``/``, which are separators, and
# NUL, which no OS writes. The O7 escape writes each one as ``%XX`` on every OS.
_WINDOWS_INVALID_CHARS = frozenset('<>"|?*') | frozenset(map(chr, range(0x01, 0x20)))


# A character ``_sanitize_portable_name`` escapes: a surrogateescape byte or one of
# ``_WINDOWS_INVALID_CHARS`` (the same test ties the two).
_NEEDS_ESCAPE = re.compile('[\udc80-\udcff<>"|?*\x01-\x1f]')


def _sanitize_portable_name(name: str) -> str:
    """O7: rewrite a name that a filesystem cannot store to a deterministic portable
    spelling. Two kinds of character are escaped as ``%XX`` (uppercase hex):

    - each surrogateescape char ``U+DC80``–``U+DCFF`` (a raw byte 0x80–0xFF that did
      not decode as UTF-8), as the byte;
    - each character Windows refuses in a name, ``<>"|?*`` and the controls
      0x01–0x1F, as its code point (``a?b`` → ``a%3Fb``). POSIX could write them, but
      then the same archive gives a different tree on Windows.

    In a name that has either, a literal ``%`` becomes ``%25``, so a *rewritten* name
    unescapes back to its bytes.

    Only names that actually carry such characters are rewritten — valid Unicode
    (including NFC/NFD forms) is representable on every filesystem and is returned
    unchanged; its cross-platform folding is the collision-tracking concern, not a
    representability one.

    A lone surrogate outside U+DC80-U+DCFF (a 7z name can keep one) is not a byte,
    and this function leaves it alone. ``apply_name_policy`` first spells it as its
    UTF-8 bytes, so it arrives here as three of them and ``hi\\ud800`` is written
    ``hi%ED%A0%80`` on every OS. ``TRUSTED`` skips both steps and writes 7-Zip's bytes
    (``disk_spelling``).

    The escaping is therefore reversible within a rewritten name, not across names: a
    stored ``%FF`` is returned verbatim and a raw ``0xFF`` byte is also written ``%FF``.
    The name alone cannot tell the two apart; ``ExtractionResult.presented_name`` can:
    after this rewrite it differs from the written name in the escaped bytes, and
    ``ExtractionResult.rewrites`` holds ``NameRewrite.PORTABLE_NAME``. A set
    ``presented_name`` alone is not enough, since an absolute-name re-root sets it
    too. The collision map sees both spellings as one key, so the second is resolved
    by the ``OverwritePolicy`` rather than silently overwriting the first.
    """
    if _NEEDS_ESCAPE.search(name) is None:
        return name
    out: list[str] = []
    for c in name:
        if "\udc80" <= c <= "\udcff":
            out.append(f"%{ord(c) - 0xDC00:02X}")
        elif c in _WINDOWS_INVALID_CHARS:
            out.append(f"%{ord(c):02X}")
        elif c == "%":
            out.append("%25")
        else:
            out.append(c)
    return "".join(out)


# The characters ``_strip_trailing_dot_space`` strips off the end of a segment, and a
# segment that ends in one: the only kind it changes or refuses (the same test ties
# the two).
_DOT_SPACE = ". "
_TRAILING_DOT_SPACE = re.compile(r"[. ](?:[\\/]|\Z)")


def _strip_trailing_dot_space(name: str) -> str:
    """O3: strip a trailing dot/space from each path segment — the portable spelling Win32
    itself produces (``stuff_etc.`` → ``stuff_etc``). Deterministic on every OS, so the
    result is identical everywhere and the O2 collision map catches any name it now clashes
    with. A segment that is *entirely* dots/spaces has no portable spelling and is rejected
    (an all-dots segment like ``...`` cannot round-trip and would collapse a path).

    A segment ends at either separator, ``/`` or ``\\``, as it does for ``_SEP_SPLIT``
    and ``collision_key``: a TAR name keeps ``\\`` as a literal character, and Windows
    then writes it as a separator, so ``foo. \\bar`` must lose its trailing space too.
    The separators themselves are kept as they are; only the segments change."""
    if _TRAILING_DOT_SPACE.search(name) is None:
        # No segment ends in a dot or a space, so none changes or is refused.
        return name

    def strip(part: str) -> str:
        # Empty (from a leading/trailing/`//` separator) and the path-navigation spellings
        # "." / ".." are structural, not trailing-dot hazards — pass them through untouched
        # ("." is the never-empty root from normalize_member_name; ".." is caught earlier by
        # check_universal). Stripping them would wrongly collapse the segment to empty.
        if part in ("", ".", ".."):
            return part
        stripped = part.rstrip(_DOT_SPACE)
        if stripped == "":
            raise FilterRejectionError(
                f"Path segment is entirely dots/spaces: {quoted(part)}",
                member_name=name,
            )
        return stripped

    return _map_segments(name, strip)


def _reject_unsafe_segments(
    path: str, *, member_name: str, where: str, link_target: str | None = None
) -> None:
    """Refuse a Windows-reserved device name or a ``:`` in any segment of ``path``.

    Both are unsafe (device capture, NTFS alternate data stream), not merely awkward,
    so ``STRICT`` and ``STANDARD`` refuse them on every platform.
    """
    if ":" not in path and _MAY_BE_RESERVED.search(path.upper()) is None:
        # Most paths: no segment can name a device. Upper-casing the whole path
        # gives every segment's upper-cased characters, so a reserved stem is in it.
        return
    for segment in _SEP_SPLIT.split(path):
        if not segment:
            continue
        if _is_reserved_segment(segment):
            raise FilterRejectionError(
                f"Windows-reserved device name in {where}: {quoted(segment)}",
                member_name=member_name,
                link_target=link_target,
            )
        if ":" in segment:
            raise FilterRejectionError(
                f"Colon in {where} segment (NTFS alternate data stream): {quoted(segment)}",
                member_name=member_name,
                link_target=link_target,
            )


# What STRICT refuses in a name rather than rewriting it (maintainer ruling
# 2026-10-31, reversing ADR 0013's rewrite for STRICT): a byte that is not UTF-8 (a
# surrogateescape char), a lone surrogate, a control character 0x01-0x1F, and ``\``.
# Each is a name another OS or reader takes differently: undecodable bytes, a newline
# that splits a listing line, a separator on Windows and a character on POSIX.
# STANDARD still writes their portable spelling (``_sanitize_portable_name``).
#
# Also DEL and the C1 controls, U+007F-U+009F (maintainer ruling 2026-12-26). Every
# file system takes them, so they have no portable spelling and STANDARD keeps them,
# but none can be seen, and U+009B is a whole CSI to a terminal that reads C1.
_STRICT_REFUSED = re.compile("[\ud800-\udfff\x01-\x1f\x7f-\x9f\\\\]")


def _reject_unportable_name(name: str) -> None:
    """Refuse, under STRICT, a name with a character of ``_STRICT_REFUSED``."""
    match = _STRICT_REFUSED.search(name)
    if match is None:
        return
    char = match.group()
    if char == "\\":
        what = "a backslash, a separator on Windows and a character elsewhere"
    elif "\udc80" <= char <= "\udcff":
        what = "bytes that are not UTF-8"
    elif "\ud800" <= char <= "\udfff":
        what = "a lone surrogate"
    else:
        what = f"the control character U+{ord(char):04X}"
    # DEL and the C1 controls are legal everywhere, so STANDARD has nothing to rewrite.
    standard = "keeps it" if "\x7f" <= char <= "\x9f" else "writes a portable spelling"
    raise FilterRejectionError(
        f"Name holds {what}. ExtractionPolicy.STRICT refuses it; STANDARD {standard}.",
        member_name=name,
    )


def apply_name_policy(member: ArchiveMember, policy: ExtractionPolicy) -> ArchiveMember:
    """Enforce the portable-name policy on ``member``'s final name.

    ``TRUSTED`` returns the member unchanged (faithful bytes, defer to the local OS).
    ``STRICT``/``STANDARD`` **reject** only the unsafe name shapes — Windows-reserved device
    names, ``:`` (NTFS alternate data stream), and bidi overrides, in the name and in a
    symlink's target, and a name segment of only dots and spaces, which Win32 would merge
    into its parent. ``STRICT`` also **rejects** a name holding a ``\\``, a control
    character 0x01-0x1F, bytes that are not UTF-8 or a lone surrogate: each reads as a
    different name on another OS or in another reader. It rejects DEL and the C1
    controls (U+007F-U+009F) too, which ``STANDARD`` keeps as they are. Both levels
    **rewrite** the merely-non-portable rest: ``STRICT`` strips trailing dots/spaces
    (O3) from the name and from a symlink's target, and both escape
    the characters Windows refuses, ``<>"|?*`` (O7). ``STANDARD`` also writes a ``\\`` as
    ``/`` and escapes 0x01-0x1F, bytes that are not UTF-8 and a lone surrogate outside
    U+DC80-U+DCFF, as its UTF-8 bytes (``hi\\ud800`` → ``hi%ED%A0%80``), so the result is
    the same on every OS; ``TRUSTED`` writes 7-Zip's bytes instead. A ``\\`` in a link
    target is written as ``/`` under both. Raises :class:`FilterRejectionError` (so the
    coordinator records ``BLOCKED``) on a rejected name; otherwise returns ``member`` or a
    rewritten ``.replace()`` copy.
    """
    if policy is ExtractionPolicy.TRUSTED:
        return member

    name = member.name

    # Bidi overrides are policy-keyed, not universal (ADR 0017). Unlike everything in
    # ``check_universal``, the *write* is completely safe: the file lands inside the
    # destination under exactly its stored bytes. What is unsafe is the name a person
    # reads back afterwards, which is a presentation problem, and presentation is the
    # axis this function owns. Running here rather than in ``check_universal`` also means
    # a caller filter that renames the member rescues it — renaming a deceptive name is
    # precisely the fix — and that ``TRUSTED`` returns above without reaching this.
    _reject_bidi_override(name, member_name=name, what="member name")
    if member.type in (MemberType.SYMLINK, MemberType.HARDLINK) and member.link_target:
        # A target carrying an override is the same disguise with an extra hop: the
        # listing shows a plausible target and the link on disk points at something that
        # reads differently.
        _reject_bidi_override(
            member.link_target, member_name=name, what=f"link target of {name!r}"
        )
    _reject_unsafe_segments(name, member_name=name, where="path")
    if member.type is MemberType.SYMLINK and member.link_target:
        # On Windows a link to ``t:stream`` names an alternate data stream of ``t``, and
        # one to ``NUL`` names the device, so a target segment is held to the rule a
        # name segment is. A hardlink target names a member, whose name is checked.
        _reject_unsafe_segments(
            member.link_target,
            member_name=name,
            where="link target",
            link_target=member.link_target,
        )

    # A trailing dot/space is silently stripped by Win32 — a legitimate macOS/Linux name
    # (e.g. a folder ending in '.'), not an attack. STRICT rewrites it to the portable
    # spelling so extraction succeeds and is identical on every OS; STANDARD/TRUSTED keep it
    # faithful. The O2 collision map catches any clash the rewrite creates. A segment of
    # only dots and spaces has no spelling Win32 keeps (``a/.../b`` would merge into
    # ``a/b``), so STANDARD refuses it as STRICT does.
    stripped = _strip_trailing_dot_space(name)  # refuses an all-dots segment under both
    if policy is ExtractionPolicy.STRICT:
        _reject_unportable_name(name)
        name = stripped
    # A TAR name keeps ``\`` as a literal character, and Windows writes it as a
    # separator. STANDARD writes it as ``/``, the tree Windows would create, on every
    # OS; under STRICT the name was refused above, so this changes nothing there. The
    # collision key already treats the two separators as one.
    name = name.replace("\\", "/")
    name = _sanitize_portable_name(_lone_surrogates_as_bytes(name))
    changes: dict[str, object] = {}
    if name != member.name:
        changes["name"] = name
    target = member.link_target
    if (
        policy is ExtractionPolicy.STRICT
        and member.type is MemberType.SYMLINK
        and target
    ):
        # STRICT strips the name of the member a link reaches, so it strips the link's
        # target too, as Win32 trims both: ``l -> notes.`` reaches ``notes`` on every
        # OS, not only where the disk trims (``disk_spelled``). A segment of only dots
        # and spaces keeps its spelling, as in ``trimmed_as_win32``.
        trimmed = trimmed_as_win32(target)
        if trimmed != target:
            changes["link_target"] = target = trimmed
    if (
        member.type in (MemberType.SYMLINK, MemberType.HARDLINK)
        and target is not None
        and "\\" in target
    ):
        # The rewritten target is what the universal check sees, so under every
        # policy but TRUSTED a target ``..\x`` is checked as ``../x``: the escape
        # Windows would resolve is caught on POSIX too. Under STANDARD, where every
        # name is written with "/" for "\", it also keeps a symlink to another member
        # live on POSIX, as it is on Windows, where the coordinator writes each "/" as
        # "\" again. A hard link still resolves by the member the reader matched to
        # its stored target, not by this string.
        changes["link_target"] = target.replace("\\", "/")
    return member.replace(**changes) if changes else member


# --- sanitize_names: a ready-made caller filter ---------------------------------------


def _collapse_dotdot(name: str) -> str:
    """``name`` with every ``..`` resolved lexically and none left over.

    ``a/../b`` becomes ``b``, as the filesystem the archive came from would read it. A
    ``..`` with nothing left to climb out of is dropped, so ``../x`` becomes ``x``, which
    is what unzip and 7-Zip do. The separators between the kept segments stay as stored:
    a TAR name keeps ``\\`` as an ordinary character on POSIX.
    """
    parts = _SEP_KEEP_SPLIT.split(name)
    if ".." not in parts:
        return name
    kept: list[str] = []  # alternating segment, separator, segment, ...
    for index in range(0, len(parts), 2):
        segment = parts[index]
        separator = parts[index + 1] if index + 1 < len(parts) else ""
        if segment == "..":
            # Drop the segment this one climbs out of, with its separator. An empty
            # or "." segment is not a directory to climb out of, so it goes too and
            # the ".." carries on to the real segment before it (a\.\..\b is b).
            while kept and kept[-2] in ("", "."):
                del kept[-2:]
            if kept:
                del kept[-2:]
            continue
        kept += [segment, separator]
    joined = "".join(kept)
    return joined.lstrip("/\\") or "."


def extracted_segments(name: str) -> list[str]:
    """The segments of the furthest-reaching path that ``name`` can extract to, under
    any extraction policy or filter, each spelled as stored.

    It makes every rewrite that can move a name between directories: the root is
    dropped (``/``, ``\\``, a drive letter and its separator), each ``..`` is resolved
    against the segments before it and dropped when nothing is left to climb out of,
    as ``sanitize_names`` resolves it (by default extraction refuses the name
    instead), and both ``/`` and ``\\`` separate segments. A trailing dot or space is
    kept, as ``STANDARD`` keeps it; :func:`collision_key` folds it. Empty and ``.`` segments go.
    ``"/a/./b/../c"`` gives ``["a", "c"]``.

    A reader that must keep members inside a folder (the payload of a macOS package,
    the data tree of a ``.deb``) compares a member's segments with the folder's, folded
    with :func:`collision_key`, so that no rewrite and no filesystem moves the member
    out. :func:`extracted_top_segment` gives the first segment only."""
    resolved = _collapse_dotdot(strip_absolute_root(name))
    return [s for s in _SEP_SPLIT.split(resolved) if s not in ("", ".")]


def extracted_top_segment(name: str) -> str:
    """The first segment of the furthest-reaching path that ``name`` can extract to, as
    stored, or ``""`` when that path is the destination itself.

    It makes the rewrites that move a name between directories: the root is dropped, as
    every policy drops it with :func:`sanitize_names` and ``STANDARD`` and ``TRUSTED``
    drop it without; each ``..`` is resolved as :func:`sanitize_names` resolves it; and
    both ``/`` and ``\\`` separate segments, as they do on Windows and in these
    rewrites. The segment keeps its spelling. :func:`extracted_top_key` also folds it
    as the filesystem may, for a test that must catch every spelling.
    """
    segments = extracted_segments(name)
    return segments[0] if segments else ""


def extracted_top_key(name: str) -> str:
    """:func:`extracted_top_segment`, folded as :func:`collision_key` folds a name under
    ``STANDARD``: case and Unicode normalization folded, and a trailing dot or space
    trimmed.

    Two names with the same key can land in one directory: ``STRICT`` trims the trailing
    dot or space, Win32 trims it too, and a case-insensitive filesystem (Windows, and
    macOS by default) makes ``D/`` and ``d/`` one directory. A reader that keeps two
    trees apart in one listing compares a member's key with the other tree's, so that no
    extraction rewrite and no filesystem moves the member into the other tree.
    """
    return collision_key(extracted_top_segment(name), ExtractionPolicy.STANDARD)


def _sanitize_segment(segment: str) -> str:
    """A path segment made writable on Windows: ``:`` becomes ``_`` and a reserved
    device name gets ``_`` after its stem (``CON.txt`` → ``CON_.txt``)."""
    segment = segment.replace(":", "_")
    if _is_reserved_segment(segment):
        stem, dot, rest = segment.partition(".")
        return stem + "_" + dot + rest
    return segment


def _sanitize_characters(name: str) -> str:
    """``name`` without bidi override/isolate characters and with each NUL as ``_``."""
    if not name.isascii():
        name = "".join(c for c in name if c not in BIDI_REORDERING_CONTROLS)
    return name.replace("\x00", "_")


def _sanitize_path(name: str) -> str:
    """Every ``sanitize_names`` rewrite of a member name."""
    name = _sanitize_characters(name)
    # Only a rooted name loses its root. A drive-relative "a:b" is kept, and the
    # segment rewrite below turns its colon into "_".
    name = _collapse_dotdot(strip_absolute_root(name))
    return _map_segments(name, _sanitize_segment)


def _sanitize_symlink_target(target: str) -> str:
    """The ``sanitize_names`` rewrite of a symlink target: characters and segments only.

    The root and every ``..`` are kept, because a symlink target is a filesystem path
    relative to the link, and ``../sibling`` or ``/etc/x`` mean what they say; one that
    escapes is refused by extraction. A target that has a Windows drive or UNC root
    once its characters are cleaned gets no segment rewrite, so extraction still
    refuses it: rewriting ``C:/x`` to ``C_/x`` would make a different link rather than
    a safe spelling of the same one. Its characters are still cleaned, so a bidi
    override hidden before the drive letter does not survive the filter.
    """
    cleaned = _sanitize_characters(target)
    if _has_windows_root(cleaned):
        return cleaned
    return _map_segments(cleaned, _sanitize_segment)


def sanitize_names(member: ArchiveMember) -> ArchiveMember:
    """Rewrite a member's name so that extraction writes it instead of refusing it.

    Pass it as ``filter=`` to ``extract_all()`` (or call it from your own filter) to
    extract every member that has a safe place to go under a rewritten name, instead of
    refusing the members with an unsafe one. It changes:

    - a rooted name (``/etc/x``, ``C:\\x``, ``\\\\host\\share\\x``): the root
      is dropped, so the member lands at ``etc/x`` inside the destination. ``STANDARD``
      and ``TRUSTED`` already do this; under ``STRICT`` it happens only with this filter.
    - a ``..`` component: resolved against the segment before it (``a/../b`` → ``b``),
      and dropped when there is none (``../x`` → ``x``).
    - a bidirectional override or isolate character: removed.
    - a Windows-reserved device name (``CON``, ``NUL.txt``) or a ``:`` in a segment:
      ``_`` is added after the reserved stem (``CON_``, ``NUL_.txt``) and ``:`` becomes
      ``_``.
    - a NUL character: becomes ``_``.

    A hardlink's target is left as stored: it names a member, not a path.

    A symlink's target gets the character and segment rewrites only (``file:stream`` →
    ``file_stream``, ``sub/NUL`` → ``sub/NUL_``), so a link to a rewritten member points
    at the name that was written. Its root and its ``..`` components are kept: it is a
    path on the filesystem, and one that points outside the destination is still
    refused. A symlink target with a Windows drive or UNC root (``C:/x``,
    ``//host/share``) gets the character rewrites only, and is still refused.

    A symlink target the archive stores as member data and that is read only after
    this filter has run (``ArchiveyConfig.read_link_targets=False``, or a streaming
    pass) gets the same rewrite: ``extract_all`` calls the filter again once the
    target is read.

    Two members can end up with the same name (``a/../x`` and ``x``). The second is then
    handled by the ``overwrite`` option like any other clash. The result's
    ``member.name`` keeps the stored name and ``path`` shows where it was written.

    Returns ``member`` unchanged when nothing needed rewriting.
    """
    changes: dict[str, object] = {}
    name = _sanitize_path(member.name)
    if name != member.name:
        changes["name"] = name
    target = member.link_target
    if target is not None and member.type is MemberType.SYMLINK:
        new_target = _sanitize_symlink_target(target)
        if new_target != target:
            changes["link_target"] = new_target
    return member.replace(**changes) if changes else member


# Whether ``\`` separates the segments of a path here. A module attribute, so a test
# can take the Windows path on POSIX.
_BACKSLASH_SEPARATES = os.sep == "\\"


def folded_name(name: str) -> str:
    """``name`` without its case and Unicode normalization: Unicode's canonical
    caseless match (The Unicode Standard, D145), composed.

    Decomposed before it is case-folded, and not only composed after: U+0390 folds to
    three characters, while its upper case composes to two that fold to two others, so
    folding the composed form keeps apart two spellings that macOS takes for one."""
    if name.isascii():
        return name.lower()
    decomposed = unicodedata.normalize("NFD", name)
    return unicodedata.normalize("NFC", decomposed.casefold())


def collision_key(name: str, policy: ExtractionPolicy) -> str:
    """A key for a member's ``name`` that two names share whenever extraction with
    ``policy`` may write them to one file, on some filesystem.

    Under ``STRICT`` and ``STANDARD`` the key folds case, Unicode normalization and
    Win32's trailing dot and space for every platform at once, so it is coarser than
    any one filesystem: names with one key may still be two files on some
    filesystem (``Straße`` and ``strasse``).

    A reader that checks where its members land (a member that must stay inside a
    folder, :func:`extracted_segments`) compares keys rather than names. ``name`` is
    relative, as a member's name is after its root is dropped.

    ``STRICT``/``STANDARD`` fold case and Unicode normalization so ``README``/``readme`` and
    NFC/NFD ``café`` collide on every platform; ``TRUSTED`` keys on the exact name (defer to
    the local OS). ``a/b`` and ``a\\b`` share a key under ``STRICT`` and ``STANDARD``,
    which write a ``\\`` as ``/`` or refuse it, and under ``TRUSTED`` on Windows, where
    it is a separator. On POSIX ``TRUSTED`` writes them as two files.

    A trailing dot or space on a segment is dropped from the key too: Win32 trims it, so
    ``foo.`` and ``foo`` are one file on Windows. ``STRICT`` has already rewritten the name;
    ``STANDARD`` keeps it, and without this the second member would silently replace the
    first on Windows and land beside it elsewhere. A segment with nothing else left keeps
    its spelling: ``.``, ``..``, and a segment of only dots and spaces, which
    ``apply_name_policy`` refuses under both policies but which reaches
    ``RunPaths.physical_key`` under ``TRUSTED`` (it keys as ``STANDARD``).
    """
    if policy is ExtractionPolicy.TRUSTED:
        if _BACKSLASH_SEPARATES:
            name = name.replace("\\", "/")
        return name.rstrip("/")
    folded = folded_name(name.replace("\\", "/").rstrip("/"))
    if not folded.endswith((".", " ")) and "./" not in folded and " /" not in folded:
        return folded
    return "/".join(segment.rstrip(". ") or segment for segment in folded.split("/"))
