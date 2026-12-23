"""compress-utils' LZO1X decoder, for the blocks of a ``.lzo`` file (``lzop_codec``).

:class:`LzoNative` is what ``LzopHandler.native`` names, built by
``call.native(optional=True)`` in this process or in a decoder child. It imports
nothing from archivey, so a child loads it without archivey's package.
"""

from __future__ import annotations

import importlib
import sys
from typing import Any


def _has_lzo(module: Any) -> bool:
    """Whether the compress-utils ``module`` was built with LZO1X. Each algorithm is a
    build option, and a build without one raises ``CompressError`` for every input,
    as it does for damaged data. ``is_available`` is in every version archivey accepts
    (0.12.1 and later). ``snappy_worker`` has the same check for Snappy."""
    try:
        return bool(module.is_available("lzo"))
    except ValueError:  # "Unknown algorithm": a name this build does not know
        return False


class LzoNative:
    """compress-utils, when ``libraries`` allows it, it imports here, and its build
    has LZO1X; otherwise nothing, and :meth:`libraries_used` says so."""

    def __init__(self, libraries: tuple[str, ...]) -> None:
        self._decompress: Any = None
        self._failed: dict[str, str] = {}
        if "compress_utils" in libraries:
            module = sys.modules.get("compress_utils")
            if module is None:
                try:
                    module = importlib.import_module("compress_utils")
                except Exception as exc:  # noqa: BLE001 - any failure means absent
                    # Found but broken (a missing shared library raises ImportError
                    # or OSError): read as if it were absent, as
                    # ``LazyOptional.load`` does in core. Only a package found on
                    # disk reaches here, so this is never a plain "not installed".
                    # ``libraries_failed`` hands it to archivey, which warns in the
                    # caller's process: a decoder child's log is not kept.
                    self._failed["compress_utils"] = repr(exc)
                    module = None
            if module is not None and _has_lzo(module):
                self._decompress = module.decompress

    def libraries_used(self) -> list[str]:
        """``["compress_utils"]`` when it decodes here, else nothing."""
        return [] if self._decompress is None else ["compress_utils"]

    def libraries_failed(self) -> dict[str, str]:
        """compress-utils, to why, when it was found but failed to import."""
        return self._failed

    def decompress(self, block: bytes, limit: int) -> bytes:
        """One raw LZO1X block, decoded to at most ``limit`` bytes. Raises
        compress-utils' ``CompressError`` for a block it refuses."""
        return self._decompress(block, "lzo", expected_size=limit)
