"""Where a decompressor can start again inside its stream: :class:`BlockStart`.

A codec whose stream is a run of blocks that decode on their own (bzip2, bzip3, lzop,
legacy LZ4, Snappy) reports each block it begins, and can be built again at one, so a
seek decodes from the nearest block rather than from the start. The codec declares
this with ``restart_points`` and its decompressor reports through
:meth:`RestartableDecompressor.block_starts`. ``FramedDecoder`` turns the reports into
seek points and builds a decompressor at one with ``CodecParams.restart``.
"""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass
from typing import Protocol

__all__ = ["BlockStart", "BlockState", "RestartableDecompressor"]


@dataclass(frozen=True)
class BlockStart:
    """A block a decompressor began, or the block a new one starts at.

    In a report (:meth:`RestartableDecompressor.block_starts`), the offsets count from
    the reporting decompressor's first input byte and first output byte, a decompressor
    built at a restart included. Passed as the restart, they are the block's offsets
    from the start of the data: the decompressor's first input byte is the block's.
    ``state`` is what a decompressor needs to start there that the block's bytes do not
    hold (lzop: the file's header). Two reports of one block compare equal.
    """

    input_offset: int
    output_offset: int
    state: Hashable = None


class RestartableDecompressor(Protocol):
    """A decompressor that reports the blocks it begins: what a codec with
    ``restart_points`` returns."""

    def block_starts(self) -> list[BlockStart]:
        """The blocks begun since the last call, in input order. A block with no
        output may be reported or left out, and a block may be reported before its
        output comes: of two at one output offset, core keeps the later."""
        ...


@dataclass(frozen=True, slots=True)
class BlockState:
    """A seek point's state at a block a decompressor can start at: the
    :attr:`BlockStart.state` the block was reported with. Equal by that state, as two
    reports of the same block are, whatever their offsets counted from. It tells a
    block, whose state may be ``None``, from the start of a further stream, which needs
    no restart."""

    state: Hashable
