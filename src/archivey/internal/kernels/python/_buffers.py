"""The input a twin takes, as the package takes it, and the sizes its one-shot kernels
check."""

from __future__ import annotations

import operator
from collections.abc import Callable
from typing import SupportsIndex

from archivey.exceptions import CorruptionError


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


def decompress_sized(
    kernel: str,
    decode: Callable[[bytes, int], bytes],
    data: bytes | bytearray | memoryview,
    out_size: int | None,
    max_size: int | None,
    *,
    noun: str = "data",
) -> bytes:
    """``data`` through ``decode``, which takes the most bytes it may give: exactly
    ``out_size`` bytes, or at most ``max_size``. Exactly one of the two is given (else
    ``TypeError``, naming ``kernel``), in the range :func:`sizes` checks. With
    ``out_size``, a result of another length raises ``CorruptionError`` (``the {noun}
    decodes to N bytes, not M``)."""
    out_size, max_size = sizes(out_size, max_size)
    limit = max_size if out_size is None else out_size
    if limit is None or (out_size is not None and max_size is not None):
        raise TypeError(
            f"{kernel}.decompress() takes exactly one of out_size= and max_size="
        )
    out = decode(raw_bytes(data), limit)
    if out_size is not None and len(out) != out_size:
        raise CorruptionError(f"the {noun} decodes to {len(out)} bytes, not {out_size}")
    return out
