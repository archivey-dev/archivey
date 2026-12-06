"""archivey's Python decoders in the API of ``archivey_speedups``.

Each module here is the Python twin of the package module of the same name, with the
classes, functions, arguments and attributes call sites use. The package's state
methods (``getstate``, ``from_state``, and ``copy`` where no call site needs it) are
left out. The twins raise archivey's errors, as the package's kernels do through
:mod:`archivey.internal.kernels.rust`.
"""

from __future__ import annotations

from typing import Any


def __getattr__(name: str) -> Any:
    # ``crc16_arc``'s twin lives with the LHA reader, which leaves core with it
    # (:func:`archivey.internal.backends.lha_reader.crc16_arc`); this name keeps the
    # kernel switch's place for it, loaded on first use.
    if name == "crc16_arc":
        from archivey.internal.backends.lha_reader import crc16_arc

        return crc16_arc
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
