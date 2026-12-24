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
    MAX_EARLY_IMPLODE,
    EarlyImplodeDecompressor,
)

if TYPE_CHECKING:
    from archivey.formats import Decompressor
    from archivey.speedups import ZipLegacyDecompressor


def _decompressor(
    config: StreamConfig, method: int, size: int | None, flags: int = 0
) -> ZipLegacyDecompressor:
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
    else 4 KiB) and ``implode_literal_tree`` (three trees, else two). With only one of
    them set, PKZIP 1.01 and 1.02 wrote other data than the rest of the writers, so such
    a member is held whole, up to 8 MiB, to tell which (``EarlyImplodeDecompressor``).
    """

    codec = Codec.IMPLODE
    # A corrupt code raises only once the bytes before it are handed out.
    holds_back_errors = True

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        size = params.unpack_size
        if size is None:
            raise UnsupportedFeatureError(
                "Implode data has no end marker: it cannot be read without its size"
            )
        flags = (IMPLODE_LARGE_WINDOW if params.implode_large_window else 0) | (
            IMPLODE_LITERAL_TREE if params.implode_literal_tree else 0
        )
        # The input held and a copy of it, and the output of each rule.
        cap = config.decoder_limits.max_decoder_memory
        max_held = (
            MAX_EARLY_IMPLODE if cap is None else min(MAX_EARLY_IMPLODE, cap // 4)
        )
        if (
            params.implode_large_window != params.implode_literal_tree
            and size <= max_held
        ):
            return EarlyImplodeDecompressor(
                size,
                large_window=params.implode_large_window,
                literal_tree=params.implode_literal_tree,
                standard=lambda: _decompressor(config, 6, size, flags),
                max_held=max_held,
            )
        return _decompressor(config, 6, size, flags)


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
