"""Points a deprecation warning at the caller's line."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import FrameType

#: Frames in these files are archivey's own, so a deprecation warning skips them to
#: reach the caller.
_INTERNAL_PREFIX = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep

#: The standard-library modules that copy an object for a caller:
#: ``dataclasses.replace``, and ``copy.replace`` on Python 3.13 and later. Every warning
#: placed with :func:`caller_stacklevel` skips their frames, which are never the
#: caller's line.
_COPYING_MODULES = frozenset({"dataclasses", "copy"})


def caller_stacklevel() -> int:
    """The ``stacklevel`` that points a warning at the caller's line.

    That is the first frame outside archivey and outside the standard library's copying
    functions (``dataclasses.replace``, ``copy.replace``). It does not depend on how
    many archivey calls lie between the two. Call it as the ``stacklevel=`` argument of
    ``warnings.warn``, from the function that warns.
    """
    frame = sys._getframe(1)
    level = 1
    while frame.f_back is not None:
        if not _passes_through(frame):
            break
        frame = frame.f_back
        level += 1
    return level


def _passes_through(frame: FrameType) -> bool:
    """Whether ``frame`` lies between the caller's line and the warning.

    A dataclass's generated ``__init__`` has no file (its name is ``<string>``), so the
    module whose globals it runs in says whose it is.
    """
    filename = frame.f_code.co_filename
    if os.path.abspath(filename).startswith(_INTERNAL_PREFIX):
        return True
    module = str(frame.f_globals.get("__name__", ""))
    if filename == "<string>":
        return module.partition(".")[0] == "archivey"
    return module in _COPYING_MODULES
