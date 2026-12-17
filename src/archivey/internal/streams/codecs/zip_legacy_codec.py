"""The DOS-era ZIP methods: Shrink (1), Reduce (2 to 5), Implode (6), DCL Implode (10).

Each decodes through archivey-speedups' ``zip_legacy`` kernel when it can run, else
through the Python decoders of :mod:`~.zip_legacy_decoder`, which give the same bytes
and errors.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from archivey.exceptions import UnsupportedFeatureError
from archivey.internal.config import StreamConfig
from archivey.internal.overrides import override
from archivey.internal.streams.codecs.base import Codec, CodecParams, StreamCodec
from archivey.internal.streams.codecs.zip_legacy_decoder import (
    IMPLODE_LARGE_WINDOW,
    IMPLODE_LITERAL_TREE,
)

if TYPE_CHECKING:
    from archivey.formats import Decompressor


def _decompressor(
    config: StreamConfig, method: int, size: int | None, flags: int = 0
) -> Decompressor:
    """ZIP ``method``'s decoder: the kernel when it can run, else the Python one."""
    # Imported here: archivey.config and the kernels import the codecs package.
    from archivey.config import ProcessIsolation
    from archivey.internal import kernels

    make = kernels.zip_legacy(
        config.excluded_libraries,
        isolated=config.process_isolation is ProcessIsolation.NATIVE_DECODERS,
    ).Decompressor
    return make(method, size, flags)


class ShrinkCodec(StreamCodec):
    """Shrink: container-only (no stream format), forward-only.

    ``params.unpack_size`` is where the data ends; without it the data ends with the
    input, which a source that runs on past it (``params.input_runs_on``) cannot give.
    """

    codec = Codec.SHRINK
    # A corrupt code raises only once the bytes before it are handed out.
    holds_back_errors = True

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        if params.unpack_size is None and params.input_runs_on:
            raise UnsupportedFeatureError(
                "Shrink data has no end marker: it cannot be read without its size "
                "from a source that goes on after it"
            )
        return _decompressor(config, 1, params.unpack_size)


class ImplodeCodec(StreamCodec):
    """Implode: container-only, forward-only.

    Needs ``params.unpack_size`` (the data has no end marker), and the two settings ZIP
    keeps in general-purpose bits 1 and 2: ``implode_large_window`` (an 8 KiB window,
    else 4 KiB) and ``implode_literal_tree`` (three trees, else two).
    """

    codec = Codec.IMPLODE
    # A corrupt code raises only once the bytes before it are handed out.
    holds_back_errors = True

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        if params.unpack_size is None:
            raise UnsupportedFeatureError(
                "Implode data has no end marker: it cannot be read without its size"
            )
        flags = (IMPLODE_LARGE_WINDOW if params.implode_large_window else 0) | (
            IMPLODE_LITERAL_TREE if params.implode_literal_tree else 0
        )
        return _decompressor(config, 6, params.unpack_size, flags)


class ReduceCodec(StreamCodec):
    """Reduce: container-only, forward-only.

    Needs ``params.unpack_size`` (the data has no end marker) and
    ``params.reduce_factor``, 1 to 4 for ZIP methods 2 to 5.
    """

    codec = Codec.REDUCE
    # A corrupt code raises only once the bytes before it are handed out.
    holds_back_errors = True

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        if params.unpack_size is None:
            raise UnsupportedFeatureError(
                "Reduce data has no end marker: it cannot be read without its size"
            )
        if params.reduce_factor is None:
            raise ValueError("Reduce needs its compression factor")
        if not 1 <= params.reduce_factor <= 4:
            raise ValueError(
                f"Reduce compression factor {params.reduce_factor} is not 1 to 4"
            )
        return _decompressor(config, 1 + params.reduce_factor, params.unpack_size)


class DclImplodeCodec(StreamCodec):
    """DCL Implode: container-only, forward-only. Its data ends with an
    end code, so it needs no size."""

    codec = Codec.DCL_IMPLODE
    # A corrupt code raises only once the bytes before it are handed out.
    holds_back_errors = True

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        return _decompressor(config, 10, params.unpack_size)
