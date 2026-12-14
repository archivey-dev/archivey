"""The input a twin takes, as the package takes it."""

from __future__ import annotations

import operator
from typing import SupportsIndex


def raw_bytes(data: bytes | bytearray | memoryview) -> bytes:
    """The bytes of ``data`` in order, as the package's kernels copy them from any
    buffer: a view of wider items or with a stride gives its bytes, not its items.
    Count and decode these, never ``data``'s items. The buffer itself is read, never
    ``__bytes__`` (a ``bytes`` subclass may give other bytes there); anything but a
    buffer raises ``memoryview``'s ``TypeError``, as in the package."""
    return data if type(data) is bytes else memoryview(data).tobytes()


def sizes(
    out_size: SupportsIndex | None, max_size: SupportsIndex | None
) -> tuple[int | None, int | None]:
    """``out_size`` and ``max_size`` as the package's one-shot kernels read them: each
    given one an int (else ``TypeError``) from 0 to 2**64 - 1 (else ``ValueError``),
    ``out_size`` checked first."""
    checked: list[int | None] = []
    for name, value in (("out_size", out_size), ("max_size", max_size)):
        if value is None:
            checked.append(None)
            continue
        size = operator.index(value)
        if not 0 <= size < 1 << 64:
            raise ValueError(f"{name} is outside 0 to 2**64 - 1")
        checked.append(size)
    return checked[0], checked[1]
