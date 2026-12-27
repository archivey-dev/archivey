"""Rename a file only if the new name is free, on Linux and macOS.

``os.rename`` replaces a taken name there. The system calls that refuse one are
``renameat2`` and ``renamex_np``. Python has no wrapper for either, so both go through
:mod:`ctypes`.
"""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from collections.abc import Callable


def _linux() -> Callable[[bytes, bytes], int]:
    renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    renameat2.argtypes = (
        *(ctypes.c_int, ctypes.c_char_p),
        *(ctypes.c_int, ctypes.c_char_p),
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    at_fdcwd, rename_noreplace = -100, 1
    return lambda src, dst: renameat2(at_fdcwd, src, at_fdcwd, dst, rename_noreplace)


def _macos() -> Callable[[bytes, bytes], int]:
    renamex_np = ctypes.CDLL(None, use_errno=True).renamex_np
    renamex_np.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    renamex_np.restype = ctypes.c_int
    rename_excl = 4
    return lambda src, dst: renamex_np(src, dst, rename_excl)


def _platform_call() -> Callable[[bytes, bytes], int] | None:
    """This system's call, or ``None`` where its C library has none."""
    try:
        if sys.platform == "linux":
            return _linux()
        if sys.platform == "darwin":
            return _macos()
    except (OSError, AttributeError):
        pass
    return None


_CALL = _platform_call()


def rename_exclusive(src: str, dst: str) -> None:
    """Rename ``src`` to ``dst`` in one step that raises ``FileExistsError`` when
    ``dst`` is taken. Any other ``OSError`` means that nothing was renamed, which is
    also how a system or a file system without such a call answers."""
    if _CALL is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS), src, None, dst)
    if _CALL(os.fsencode(src), os.fsencode(dst)) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), src, None, dst)
