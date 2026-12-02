"""``shutil.which`` for the external tools archivey looks for at each archive open,
with a search that finds nothing remembered for a few seconds, while nothing it
depended on changes.

A RAR open without ``unrar`` installed searches ``PATH`` three times (``unrar`` and
``rar`` for the reader, ``unar`` for the fallback). On Windows each search tries every
``PATH`` folder with every ``PATHEXT`` extension: about 950 file checks, 9 ms, on a
GitHub runner, so 50 ms per open (issue #1872). A miss is kept with what it depended
on: the ``PATH`` value, ``PATHEXT``, the working directory (Windows searches it first,
and an empty or relative ``PATH`` entry names it), whether
``NoDefaultCurrentDirectoryInExePath`` is set (it turns that Windows search off), and
the modification time of each folder searched, taken after the search (which then
runs once more, so the miss kept matches the folder times kept with it). Adding,
removing or renaming a file in a folder changes the folder's time, so a tool
installed into a folder already on ``PATH`` is found on the next call. Some installs
change no folder on ``PATH``: a file that only gains its execute bit, or a symlink on
``PATH`` whose target appears elsewhere. So a kept miss also expires after
:data:`MISS_SECONDS`, and a tool installed any way is found within that time. A
hit is not cached and costs only the search: the caller probes and caches what it
finds by its own stat identity.
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time

#: How long a miss is kept at most, in seconds.
MISS_SECONDS = 5.0

# Distinct (name, PATH) pairs remembered; past this the whole cache starts again.
_MAX_MISSES = 64

_Stamp = tuple[int | None, ...]
_Key = tuple[str, str, str, str, bool]

# Each kept miss: its folder times and when it was seen (``time.monotonic``).
_misses: dict[_Key, tuple[_Stamp, float]] = {}
_lock = threading.Lock()


def _folders(path_env: str, cwd: str) -> list[str]:
    """The folders a search looks in: each ``PATH`` entry, relative ones joined to
    ``cwd``, and ``cwd`` itself first when it is searched (``""`` when it is not)."""
    folders = [
        os.path.join(cwd, folder) for folder in path_env.split(os.pathsep) if folder
    ]
    if cwd:
        folders.insert(0, cwd)
    return folders


def _searches_cwd(path_env: str) -> bool:
    """Whether ``shutil.which`` looks in the working directory: always on Windows, and
    anywhere through an empty or relative ``PATH`` entry."""
    return sys.platform == "win32" or any(
        not os.path.isabs(folder) for folder in path_env.split(os.pathsep)
    )


def _stamp(folders: list[str]) -> _Stamp:
    stamps: list[int | None] = []
    for folder in folders:
        try:
            stamps.append(os.stat(folder).st_mtime_ns)
        except OSError:
            stamps.append(None)
    return tuple(stamps)


def which(name: str, path_env: str) -> str | None:
    """``shutil.which(name, path=path_env)``, without searching again after a miss
    for up to :data:`MISS_SECONDS`, while ``PATH``, ``PATHEXT``, the working
    directory, the Windows current-directory setting and each folder's modification
    time are unchanged."""
    try:
        cwd = os.getcwd() if _searches_cwd(path_env) else ""
    except OSError:
        return shutil.which(name, path=path_env)
    key: _Key = (
        name,
        path_env,
        os.environ.get("PATHEXT", ""),
        cwd,
        "NoDefaultCurrentDirectoryInExePath" in os.environ,
    )
    with _lock:
        kept = _misses.get(key)
    if kept is not None:
        stamp, seen = kept
        if (
            time.monotonic() - seen < MISS_SECONDS
            and _stamp(_folders(path_env, cwd)) == stamp
        ):
            return None
        with _lock:
            _misses.pop(key, None)
    found = shutil.which(name, path=path_env)
    if found is None:
        # Taken after the search, so a hit pays for no folder it did not reach. The
        # search runs again after the stamp: a tool installed between the first
        # search and the stamp is found now, and the miss kept holds the folder
        # times it was seen with.
        stamp = _stamp(_folders(path_env, cwd))
        found = shutil.which(name, path=path_env)
        if found is None:
            with _lock:
                if len(_misses) >= _MAX_MISSES:
                    _misses.clear()
                _misses[key] = (stamp, time.monotonic())
    return found


def clear_cache() -> None:
    """Forget every remembered miss. For tests."""
    with _lock:
        _misses.clear()
