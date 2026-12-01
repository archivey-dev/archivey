"""``shutil.which`` for the external tools archivey looks for at each archive open,
with a search that finds nothing remembered until it could give another answer.

A RAR open without ``unrar`` installed searches ``PATH`` three times (``unrar`` and
``rar`` for the reader, ``unar`` for the fallback). On Windows each search tries every
``PATH`` folder with every ``PATHEXT`` extension: about 950 file checks, 9 ms, on a
GitHub runner, so 50 ms per open (issue #1872). A miss is not simply cached for the
process, since a tool installed later must be found without a restart. It is kept
with what it depended on: the ``PATH`` value, ``PATHEXT``, the working directory
(Windows searches it first), and the modification time of each folder searched.
Adding, removing or renaming a file in a folder changes the folder's time, so a tool
installed into a folder already on ``PATH`` is found on the next call; checking costs
one ``stat`` per folder. A hit is not cached: the caller probes and caches what it
finds by its own stat identity.
"""

from __future__ import annotations

import os
import shutil
import sys
import threading

# Distinct (name, PATH) pairs remembered; past this the whole cache starts again.
_MAX_MISSES = 64

_Stamp = tuple[int | None, ...]

_misses: dict[tuple[str, str, str, str], _Stamp] = {}
_lock = threading.Lock()


def _folders(path_env: str, cwd: str) -> list[str]:
    folders = [folder for folder in path_env.split(os.pathsep) if folder]
    if sys.platform == "win32":
        folders.insert(0, cwd)
    return folders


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
    while ``PATH``, ``PATHEXT``, the working directory and each folder's modification
    time are unchanged."""
    try:
        cwd = os.getcwd() if sys.platform == "win32" else ""
    except OSError:
        cwd = ""
    key = (name, path_env, os.environ.get("PATHEXT", ""), cwd)
    stamp = _stamp(_folders(path_env, cwd))
    with _lock:
        if _misses.get(key) == stamp:
            return None
    found = shutil.which(name, path=path_env)
    with _lock:
        if found is None:
            if len(_misses) >= _MAX_MISSES:
                _misses.clear()
            _misses[key] = stamp
        else:
            _misses.pop(key, None)
    return found


def clear_cache() -> None:
    """Forget every remembered miss. For tests."""
    with _lock:
        _misses.clear()
