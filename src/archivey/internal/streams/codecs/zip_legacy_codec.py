"""The DOS-era ZIP methods as :class:`~archivey.formats.CodecHandler` classes: Shrink
(1), Reduce (2 to 5), Implode (6), DCL Implode (10).

Each decodes through archivey-speedups' ``zip_legacy`` kernel when it can run, else
through the Python decoders of :mod:`~.zip_legacy_decoder`, which give the same bytes
and errors.

This module uses public archivey names only, as a codec outside archivey would: it
leaves core with the legacy formats (``openspec/changes/plugin-platform``). Until the
manifest lists codecs, core's codec table names these handlers and loads them on the
first decode (``internal/streams/codecs/core_handler.py``).
"""

from __future__ import annotations

import typing
from typing import TYPE_CHECKING

from archivey.exceptions import UnsupportedFeatureError
from archivey.formats import CodecCall, CodecHandler
from archivey.internal.streams.codecs.zip_legacy_decoder import (
    IMPLODE_LARGE_WINDOW,
    IMPLODE_LITERAL_TREE,
    MAX_EARLY_IMPLODE,
    EarlyImplodeDecompressor,
    decompressor as python_decompressor,
)
from archivey.speedups import ZipLegacyFactory

if TYPE_CHECKING:
    from typing_extensions import override

    from archivey.formats import Decompressor
    from archivey.speedups import ZipLegacyDecompressor
else:
    override = getattr(typing, "override", lambda method: method)


class _LegacyHandler(CodecHandler):
    """What the four share: a member method only, decoded forward only, where a corrupt
    code raises only once the bytes before it are handed out. Both decoders raise
    archivey's own exceptions, so there is none to translate."""

    concatenated = False
    holds_back_errors = True


def _decompressor(
    call: CodecCall, method: int, size: int | None, flags: int = 0
) -> ZipLegacyDecompressor:
    """ZIP ``method``'s decoder: the kernel when it can run, else the Python one."""
    make: ZipLegacyFactory = call.speedup("zip_legacy") or python_decompressor
    return make(method, size, flags)


def _needed_size(call: CodecCall, name: str) -> int:
    if call.size is None:
        raise UnsupportedFeatureError(
            f"{name} data has no end marker: it cannot be read without its size"
        )
    return call.size


class ShrinkHandler(_LegacyHandler):
    """Shrink. ``call.size`` is where the data ends; without it the data ends with the
    input, which a source that runs on past it (``call.input_runs_on``) cannot give."""

    @override
    def decompressor(self, call: CodecCall) -> Decompressor:
        if call.size is None and call.input_runs_on:
            raise UnsupportedFeatureError(
                "Shrink data has no end marker: it cannot be read without its size "
                "from a source that goes on after it"
            )
        return _decompressor(call, 1, call.size)


class ImplodeHandler(_LegacyHandler):
    """Implode. Its two settings are ZIP's general-purpose bits 1 (an 8 KiB window, else
    4 KiB) and 2 (three Shannon-Fano trees, else two). With only one of them set, PKZIP
    1.01 and 1.02 wrote other data than the rest of the writers, so such a member is held
    whole, up to 8 MiB, to tell which (``EarlyImplodeDecompressor``)."""

    @override
    def decompressor(self, call: CodecCall) -> Decompressor:
        size = _needed_size(call, "Implode")
        flags = call.method_flags & (IMPLODE_LARGE_WINDOW | IMPLODE_LITERAL_TREE)
        # The input held and a copy of it, and the output of each rule.
        cap = call.limits.max_decoder_memory
        max_held = (
            MAX_EARLY_IMPLODE if cap is None else min(MAX_EARLY_IMPLODE, cap // 4)
        )
        one_flag = flags in (IMPLODE_LARGE_WINDOW, IMPLODE_LITERAL_TREE)
        if one_flag and size <= max_held:
            return EarlyImplodeDecompressor(
                size,
                large_window=flags == IMPLODE_LARGE_WINDOW,
                literal_tree=flags == IMPLODE_LITERAL_TREE,
                standard=lambda: _decompressor(call, 6, size, flags),
                max_held=max_held,
            )
        return _decompressor(call, 6, size, flags)


class ReduceHandler(_LegacyHandler):
    """Reduce. The method number holds its compression factor: ZIP methods 2 to 5 are
    factors 1 to 4."""

    @override
    def decompressor(self, call: CodecCall) -> Decompressor:
        size = _needed_size(call, "Reduce")
        method = call.method_id
        if not (isinstance(method, int) and 2 <= method <= 5):
            raise UnsupportedFeatureError(
                "Reduce data cannot be read without its ZIP method number, 2 to 5, "
                f"which holds its compression factor (got {method!r})"
            )
        return _decompressor(call, method, size)


class DclImplodeHandler(_LegacyHandler):
    """DCL Implode. Its data ends with an end code, so it needs no size."""

    @override
    def decompressor(self, call: CodecCall) -> Decompressor:
        return _decompressor(call, 10, call.size)
