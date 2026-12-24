"""PPMd: 7z's PPMd7 (variant H) and ZIP method 98's PPMd8, decoded by archivey-speedups
when it can run, else by pyppmd.

The parameters come from the container: a 7z coder's properties blob, or ZIP's order,
memory size and restore method. The declared model memory is checked against
``DecoderLimits`` before a decoder is built. archivey-speedups' decoder is Rust with
checked memory access, so it runs as the other kernels do: in this process unless
``process_isolation`` is ``NATIVE_DECODERS``. pyppmd has crashed on damaged data, so it
runs in a child process unless ``process_isolation`` is ``NONE`` (``ppmd_decoder``,
``ppmd_child``).
"""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING, BinaryIO, NamedTuple

from archivey.config import ProcessIsolation
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    TruncatedError,
    UnsupportedFeatureError,
    exception_detail,
)
from archivey.internal.config import (
    StreamConfig,
    check_decoder_memory,
)
from archivey.internal.excluded_libraries import NO_EXCLUSIONS, LibrariesOff
from archivey.internal.overrides import override
from archivey.internal.streams.codecs import deps
from archivey.internal.streams.codecs.base import (
    Codec,
    CodecParams,
    CodecSource,
    StreamCodec,
)
from archivey.internal.streams.codecs.ppmd_child import ppmd_child_unavailable_reason
from archivey.internal.streams.codecs.ppmd_decoder import PpmdDecompressorStream
from archivey.internal.streams.decompressor_stream import truncated_message
from archivey.types import BackendKindStr, MissingComponent, OptionalLibrary

if TYPE_CHECKING:
    from archivey.formats import Decompressor

# 7-Zip's PPMd7 property bounds (``PPMD7_MIN_ORDER`` .. ``PPMD7_MAX_MEM_SIZE`` in
# C/Ppmd7.h). Its decoder refuses properties outside them as unsupported
# (``E_NOTIMPL`` in CPP/7zip/Compress/PpmdDecoder.cpp).
_PPMD7_MIN_ORDER = 2
_PPMD7_MAX_ORDER = 64
_PPMD7_MIN_MEM_SIZE = 1 << 11
_PPMD7_MAX_MEM_SIZE = 0xFFFFFFFF - 12 * 3


def parse_ppmd_var_h_properties(properties: bytes | None) -> tuple[int, int]:
    """Parse 7z PPMd var.H coder properties → ``(order, mem_size)``."""

    if properties is None:
        raise ValueError("PPMd requires coder properties (order + mem size)")
    if len(properties) == 5:
        order, mem = struct.unpack("<BL", properties)
    elif len(properties) == 7:
        order, mem, _, _ = struct.unpack("<BLBB", properties)
    else:
        raise ValueError(
            f"unsupported PPMd properties length {len(properties)} (expected 5 or 7)"
        )
    return int(order), int(mem)


def _check_ppmd7_properties(order: int, mem_size: int) -> None:
    """Refuse a PPMd7 order or memory size outside 7-Zip's bounds, as 7-Zip does."""
    if not _PPMD7_MIN_ORDER <= order <= _PPMD7_MAX_ORDER:
        raise UnsupportedFeatureError(
            f"7z PPMd order {order} is outside 7-Zip's range "
            f"{_PPMD7_MIN_ORDER}..{_PPMD7_MAX_ORDER}"
        )
    if not _PPMD7_MIN_MEM_SIZE <= mem_size <= _PPMD7_MAX_MEM_SIZE:
        raise UnsupportedFeatureError(
            f"7z PPMd memory size {mem_size} is outside 7-Zip's range "
            f"{_PPMD7_MIN_MEM_SIZE}..{_PPMD7_MAX_MEM_SIZE}"
        )


class _Model(NamedTuple):
    """The settings the container stores for one PPMd stream."""

    variant: int
    order: int
    mem_size: int


def _model(params: CodecParams, config: StreamConfig) -> _Model:
    """The stream's settings, its memory checked against ``DecoderLimits``: ZIP method 98
    gives order and memory directly (PPMd8), 7z a var.H properties blob (PPMd7)."""
    if params.ppmd_order is not None:
        if params.ppmd_mem_size is None:
            raise ValueError("ZIP PPMd requires ppmd_order and ppmd_mem_size")
        check_decoder_memory(
            params.ppmd_mem_size,
            limits=config.decoder_limits,
            what="ZIP PPMd8 memory size",
            usage=config.usage,
        )
        return _Model(8, params.ppmd_order, params.ppmd_mem_size)
    if params.input_runs_on:
        raise ValueError("input_runs_on needs PPMd8: PPMd7 has no end mark")
    order, mem_size = parse_ppmd_var_h_properties(params.properties)
    check_decoder_memory(
        mem_size,
        limits=config.decoder_limits,
        what="7z PPMd var.H memory size",
        usage=config.usage,
    )
    # After the cap, so a declaration over it still names the cap.
    _check_ppmd7_properties(order, mem_size)
    return _Model(7, order, mem_size)


class PpmdCodec(StreamCodec):
    codec = Codec.PPMD
    requirement = MissingComponent(
        OptionalLibrary.PYPPMD,
        "pip install archivey[recommended]",
        ("ppmd",),
        reason=deps.unused_reason(OptionalLibrary.PYPPMD),
    )

    # archivey-speedups' decoder hands out the bytes before an error first. pyppmd's has
    # a stream of its own (``PpmdDecompressorStream``), which does not read this.
    holds_back_errors = True

    @override
    def _backend_present(self) -> bool:
        return deps.pyppmd.available()

    @override
    def available(self, excluded: LibrariesOff = NO_EXCLUSIONS) -> bool:
        if super().available(excluded):
            return True
        from archivey.internal import kernels

        # Whether the installed package has the decoder, wherever it would run.
        return kernels.ppmd(excluded, isolated=False) is not None

    @override
    def backend_uses(self) -> tuple[tuple[BackendKindStr, str], ...]:
        # ``open`` records the one it chose.
        return ()

    @override
    def open(
        self, source: CodecSource, params: CodecParams, config: StreamConfig
    ) -> BinaryIO:
        """Decode with archivey-speedups when it can run, else with pyppmd."""
        # Imported here: the kernels import the codecs package.
        from archivey.internal import kernels

        make = kernels.ppmd(
            config.excluded_libraries,
            isolated=config.process_isolation is ProcessIsolation.NATIVE_DECODERS,
        )
        if make is not None:
            library = OptionalLibrary.ARCHIVEY_SPEEDUPS
            stream = self.open_framed(source, params, config)
        else:
            library = OptionalLibrary.PYPPMD
            stream = self._open_pyppmd(source, params, config)
        if config.usage is not None:
            config.usage.note_backend("library", library.value, self.stream_name)
        return stream

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        """archivey-speedups' decoder, for :meth:`open_framed`."""
        from archivey.internal import kernels

        make = kernels.ppmd(
            config.excluded_libraries,
            isolated=config.process_isolation is ProcessIsolation.NATIVE_DECODERS,
        )
        assert make is not None, "open() chose this decoder"
        variant, order, mem_size = _model(params, config)
        return make(
            variant,
            order,
            mem_size,
            restore_method=params.ppmd_restore_method,
            size=params.unpack_size,
        )

    def _refuse_without_a_child(self, config: StreamConfig) -> None:
        """Raise ``ResourceUnavailableError`` when archivey-speedups could decode this
        in this process and only a decoder child is missing. pyppmd would need a child
        too, so neither installing it nor ``NONE``, its own advice, is the way out."""
        from archivey.internal import kernels
        from archivey.internal.kernels.child import no_child_reason
        from archivey.internal.streams.codecs.decoder_child import isolation_error

        if (
            config.process_isolation is ProcessIsolation.NATIVE_DECODERS
            and kernels.ppmd(config.excluded_libraries, isolated=False) is not None
        ):
            why = (
                no_child_reason()
                or ppmd_child_unavailable_reason()
                or "it cannot be started"
            )
            raise isolation_error(f"No decoder process for PPMd: {why}")

    def _open_pyppmd(
        self,
        source: CodecSource,
        params: CodecParams,
        config: StreamConfig,
    ) -> BinaryIO:
        # Every PPMd member pyppmd decodes runs in a child unless NONE, so this process
        # does not import pyppmd then (it re-enables the GIL on a free-threaded build).
        excluded = config.excluded_libraries
        if self.excluded_by(excluded):
            present = False
        elif config.process_isolation is ProcessIsolation.NONE:
            present = deps.pyppmd.load() is not None
        else:
            present = deps.pyppmd.available()
        if not present or ppmd_child_unavailable_reason() is not None:
            self._refuse_without_a_child(config)
        if not present:
            raise self._missing("PPMd streams", excluded=excluded)
        model = _model(params, config)
        # Prefer an explicit ``pack_size``; fall back to the sized source length
        # (``SlicingStream`` / path size) filled into ``compressed_input_size`` by
        # ``open_codec_stream``.
        pack_size = params.pack_size
        if pack_size is None:
            pack_size = config.compressed_input_size
        return PpmdDecompressorStream(
            source,
            order=model.order,
            mem_size=model.mem_size,
            variant=model.variant,
            restore_method=params.ppmd_restore_method,
            unpack_size=params.unpack_size,
            pack_size=pack_size,
            max_held_input=config.decoder_limits.max_ppmd_held_input,
            collector=config.collector,
            refuse_input_after_end=config.refuse_input_after_end,
            input_runs_on=params.input_runs_on,
            isolation=config.process_isolation,
        )

    @override
    def translate(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, ValueError):
            if "Not enough data for starting" in str(exc):
                # pyppmd's own refusal of input that ends inside the range coder's
                # first bytes, before it decodes anything.
                return TruncatedError(
                    f"{truncated_message('PPMd')}: {exception_detail(exc)}"
                )
            return CorruptionError(
                f"Error reading PPMd stream: {exception_detail(exc)}"
            )
        pyppmd = deps.pyppmd.loaded()
        if pyppmd is not None and isinstance(exc, getattr(pyppmd, "PpmdError", ())):
            return CorruptionError(
                f"Error reading PPMd stream: {exception_detail(exc)}"
            )
        # A corrupt PPMd8 payload can surface as SystemError from the C extension.
        if isinstance(exc, SystemError):
            return CorruptionError(
                f"Error reading PPMd stream: {exception_detail(exc)}"
            )
        return None
