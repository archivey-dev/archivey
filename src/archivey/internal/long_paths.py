"""Paths past Windows' ``MAX_PATH`` for the filesystem calls extraction makes.

Win32 refuses a path of 260 UTF-16 code units or more (248 for a directory it creates)
unless the machine sets ``LongPathsEnabled``, and reports it as a missing path. An
archive that extracts in full on POSIX then fails on Windows partway down a deep tree. A
path in the extended form, ``\\\\?\\C:\\...`` (``\\\\?\\UNC\\server\\share\\...`` for a
network path), has no such limit, so on Windows every filesystem call the extraction
makes under the destination takes its path through :func:`long_path`.

The extended form is for the call only. Results, errors and diagnostics name a path
as the caller would write it: :func:`plain` strips the prefix from what a call hands
back (``os.path.realpath``, an ``OSError``'s file names). The path-safety checks compare
those plain paths with the destination root.

Only a path at or past :data:`_SHORT_LIMIT` UTF-16 code units, once absolute, gets the
prefix: Win32 measures ``MAX_PATH`` in those units, and a character past U+FFFF (an
emoji) takes two of them. A shorter one is passed as given, so its behaviour is the one
Windows has always had. Win32 normalizes a path before the prefix is added
(``ntpath.abspath``, which on Windows is ``GetFullPathNameW``): separators, ``.`` and
``..`` components, and trailing dots and spaces on a component are treated as for a
short path, so the extended form names the file the short form would.
"""

from __future__ import annotations

import errno
import ntpath
import os
from collections.abc import Callable

# A module attribute, not ``os.name`` at each use, so a test can take the Windows path
# on POSIX.
_ENABLED = os.name == "nt"

# Below MAX_PATH (260) and CreateDirectory's 248 with room to spare: extraction adds a
# temporary name of up to 46 characters (``.archivey-tmp-`` and a uuid4) to a directory
# that passed through here.
_SHORT_LIMIT = 200

_EXTENDED = "\\\\?\\"
_EXTENDED_UNC = "\\\\?\\UNC\\"
_DEVICE = "\\\\.\\"

# What :func:`plain` strips: each extended prefix, and what it stands for.
_PREFIXES: tuple[tuple[str, str], ...] = ((_EXTENDED_UNC, "\\\\"), (_EXTENDED, ""))


def long_path(path: str | os.PathLike[str]) -> str | os.PathLike[str]:
    """``path`` for a filesystem call: in the extended form on Windows when it is long,
    else ``path`` itself."""
    if not _ENABLED:
        return path
    return extended(os.fspath(path))


def extended(path: str) -> str:
    """``path`` in the extended form when it is :data:`_SHORT_LIMIT` UTF-16 code units
    or more once absolute; else ``path`` unchanged. A path already in the extended form
    or the device namespace (``\\\\.\\``) is unchanged too."""
    if path.startswith((_EXTENDED, _DEVICE)):
        return path
    # Normalizing cannot lengthen an absolute path, so a short one needs no
    # ``GetFullPathNameW`` to be measured.
    if ntpath.isabs(path) and utf16_length(path) < _SHORT_LIMIT:
        return path
    full = ntpath.abspath(path)
    if utf16_length(full) < _SHORT_LIMIT or full.startswith((_EXTENDED, _DEVICE)):
        return path
    if full.startswith("\\\\"):
        return _EXTENDED_UNC + full[2:]
    return _EXTENDED + full


def utf16_length(path: str) -> int:
    """The length of ``path`` in UTF-16 code units, as Win32 counts it."""
    if path.isascii():
        return len(path)
    # ``surrogatepass``: a Windows name can hold a lone surrogate, one unit.
    return len(path.encode("utf-16-le", "surrogatepass")) // 2


def plain(path: str) -> str:
    """``path`` without an extended prefix: how the caller would write it."""
    for prefix, replacement in _PREFIXES:
        if path.startswith(prefix):
            return replacement + path[len(prefix) :]
    return path


def plain_os_error(exc: OSError) -> None:
    """Name the paths in ``exc`` without the extended prefix, in place."""
    for attr in ("filename", "filename2"):
        value = getattr(exc, attr, None)
        if isinstance(value, str):
            setattr(exc, attr, plain(value))


def make_dirs(
    path: str | os.PathLike[str],
    before: Callable[[list[str]], None] | None = None,
    made: list[str] | None = None,
) -> list[str]:
    """``os.makedirs(path, exist_ok=True)`` as a loop, each call through
    :func:`long_path`; returns the directories it made, nearest the root first, as
    spelled from ``path``.

    ``os.makedirs`` recurses once per missing parent, so a directory deeper than the
    interpreter's recursion limit (an archive member named ``a/a/a/…/f``) would raise
    ``RecursionError`` there, which is outside the library's error contract. Like
    ``os.makedirs``, an existing directory, or a symlink to one, is accepted at every
    level, and anything else in the way raises the ``OSError`` that ``os.mkdir`` gives.

    ``before`` is called once, before the first directory is made, with the
    directories this call will make, nearest the root first: the missing ancestors of
    ``path``, and ``path`` itself unless something is already there (a directory, or a
    link to one, is made by nobody). What it raises stops the call with nothing made.
    It is not called when the ancestor that is there is not a directory: nothing can
    be made under that one, and the call raises what ``os.mkdir`` would.

    ``made`` is the list to return, for a caller that needs it when the call raises: it
    then holds the directories made before the error.
    """
    target = os.fspath(path)
    # The missing ancestors, nearest first; an existing one ends the chain.
    missing = []
    probe = target
    while True:
        head = os.path.dirname(probe)
        if not head or head == probe or os.path.exists(long_path(head)):
            break
        missing.append(head)
        probe = head
    if before is not None:
        if head and head != probe and not os.path.isdir(long_path(head)):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), probe)
        planned = list(reversed(missing))
        if not os.path.exists(long_path(target)):
            planned.append(target)
        before(planned)
    if made is None:
        made = []
    for ancestor in reversed(missing):
        # As in os.makedirs, an ancestor that is there after all (made since the
        # check, or a link that does not resolve) is left for the next mkdir to report.
        try:
            os.mkdir(long_path(ancestor))
        except FileExistsError:
            continue
        made.append(ancestor)
    try:
        os.mkdir(long_path(target))
    except OSError:
        if not os.path.isdir(long_path(target)):
            raise
    else:
        made.append(target)
    return made
