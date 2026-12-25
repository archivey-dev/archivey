"""Points a deprecation warning at the caller's line."""

from __future__ import annotations

import os
import sys

#: Frames in these files are archivey's own, so a deprecation warning skips them to
#: reach the caller.
_INTERNAL_PREFIX = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep


def caller_stacklevel() -> int:
    """The ``stacklevel`` that points a warning at the first frame outside archivey.

    For a warning raised deep inside a conversion, where the depth depends on the entry
    point: a deprecated format name such as ``"BROTLI"`` may arrive through
    ``open_archive(format=)`` or through a ``FormatPolicy``. Call it as the
    ``stacklevel=`` argument of ``warnings.warn``, from the function that warns.
    """
    frame = sys._getframe(1)
    level = 1
    while frame.f_back is not None:
        filename = os.path.abspath(frame.f_code.co_filename)
        if not filename.startswith(_INTERNAL_PREFIX):
            break
        frame = frame.f_back
        level += 1
    return level
