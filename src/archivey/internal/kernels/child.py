"""archivey-speedups' decoding kernels in a decoder child, for ``NATIVE_DECODERS``.

``ProcessIsolation.NATIVE_DECODERS`` promises that no native decoder runs in this
process, so under it the native decoding kernels run in archivey's decoder child, as
zlib and lzma do (openspec change ``rust-codecs-package``, question 13); BCJ2, which has
no child proxy, takes its Python twin there instead (``_select.py``).
:func:`open_kernels` gives a stand-in for the ``archivey_speedups`` module whose kernel
objects each live in a child of their own (``decoder_worker._Codecs``): the wrappers in
:mod:`archivey.internal.kernels.rust` use it as they use the module, so the
bytes and errors are the same as in-process. The package is never imported here.

A panic in the child comes back as :class:`ChildPanic`, which
:func:`archivey.internal.kernels.is_panic` counts as a panic, so it reaches the caller
as ``CorruptionError`` as in-process. When no child can start, or the child cannot
import the package, :func:`open_kernels` returns ``None`` and the call site uses its
Python twin in this process: Python is not native, so the promise holds, and the read
gives the same bytes as without the package.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, cast

from archivey.exceptions import ResourceUnavailableError
from archivey.internal import logs
from archivey.internal.excluded_libraries import LibrariesOff
from archivey.internal.streams.codecs import deps
from archivey.internal.streams.codecs.decoder_child import (
    DecoderChild,
    DecoderChildImportError,
    DecoderChildStartError,
    decoder_child_unavailable_reason,
    isolation_error,
)
from archivey.internal.streams.codecs.isolated import _ChildProxy
from archivey.types import OptionalLibrary

# The decoder worker's name for archivey-speedups (``decoder_worker.LOADERS``).
_CODEC = "archivey_speedups"


class ChildPanic(Exception):
    """A Rust panic in a kernel in the decoder child (``decoder_worker.KernelPanic``)."""


class ChildCodecError(ValueError):
    """Stand-in for ``archivey_speedups.CodecError`` raised in the decoder child."""


class ChildCorruptDataError(ChildCodecError):
    """Stand-in for ``archivey_speedups.CorruptDataError``."""


class ChildTruncatedDataError(ChildCodecError):
    """Stand-in for ``archivey_speedups.TruncatedDataError``."""


class ChildUnsupportedDataError(ChildCodecError):
    """Stand-in for ``archivey_speedups.UnsupportedDataError``."""


_ERRORS: dict[tuple[str, str], type[Exception]] = {
    # ``_speedups`` is the ``__module__`` PyO3 gives the exceptions the extension module
    # creates (``create_exception!(_speedups, ...)`` in lib.rs), not the package's name;
    # ``test_the_packages_errors_have_the_module_the_child_matches`` checks it.
    ("_speedups", "CodecError"): ChildCodecError,
    ("_speedups", "CorruptDataError"): ChildCorruptDataError,
    ("_speedups", "TruncatedDataError"): ChildTruncatedDataError,
    ("_speedups", "UnsupportedDataError"): ChildUnsupportedDataError,
    # The worker runs as ``__main__``, so the module is not matched.
    ("*", "KernelPanic"): ChildPanic,
}


def _start(*, stateless: bool = False) -> DecoderChild:
    """A decoder child holding archivey-speedups, or ``ResourceUnavailableError`` when
    none can start: one started already (:func:`open_kernels`), so a later one failing
    is an environment fault, reported as for the other decoders."""
    reason = decoder_child_unavailable_reason(_CODEC)
    if reason is not None:
        raise isolation_error(reason)
    try:
        return DecoderChild(_CODEC, known=_ERRORS, stateless=stateless)
    except DecoderChildStartError as exc:
        raise isolation_error(str(exc)) from exc


class _KernelProxy(_ChildProxy):
    """A kernel object in a child. The attributes the child reports with each reply
    (``decoder_worker._Codecs.report``) come with an ``OK`` reply only, so a call
    that raised asks for them again: a wrapper may read some after an error."""

    def _call(self, method: str, data: bytes | None, *args: object) -> bytes:
        try:
            return self._child.call(method, data, args)
        except Exception:
            try:
                self._child.call("report", None)
            except Exception:  # noqa: BLE001, S110 - the call's own error is raised
                pass
            raise


class _Counted(_KernelProxy):
    """A kernel object with ``total_in`` and ``total_out``."""

    @property
    def total_in(self) -> int:
        return cast("int", self._child.reported("total_in"))

    @property
    def total_out(self) -> int:
        return cast("int", self._child.reported("total_out"))


class ChildBranchDecoder(_Counted):
    """``filters.Arm64Decoder`` or ``RiscvDecoder`` in a child."""

    def decode(self, data: bytes) -> bytes:
        return self._call("decode", data)

    def flush(self) -> bytes:
        return self._call("flush", None)


class ChildLzwDecompressor(_Counted):
    """``lzw.Decompressor`` in a child."""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        return self._call("decompress", data, max_length)

    def flush(self, max_length: int = -1) -> bytes:
        return self._call("flush", None, max_length)

    @property
    def eof(self) -> bool:
        return self._child.flag("eof")

    @property
    def needs_input(self) -> bool:
        return self._child.flag("needs_input")

    @property
    def truncation(self) -> str | None:
        return cast("Any", self._child.reported("truncation"))

    @property
    def header_params(self) -> tuple[int, bool] | None:
        return cast("Any", self._child.reported("header_params"))

    @property
    def nine_bit_widens(self) -> bool | None:
        return cast("Any", self._child.reported("nine_bit_widens"))

    @property
    def clear_offsets(self) -> list[tuple[int, int]]:
        # A fresh list, as the Rust getter and the twin give: the report is reused.
        return list(cast("Any", self._child.reported("clear_offsets")))

    @property
    def unused_data(self) -> bytes:
        # A .Z stream ends where its input ends: nothing follows it. (Not reported:
        # LZX's getter copies its buffered input, and no proxy of LZX reads it.)
        return b""


class ChildLzhDecompressor(_KernelProxy):
    """``lzh.Decompressor`` in a child."""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        return self._call("decompress", data, max_length)

    def flush(self, max_length: int = -1) -> bytes:
        return self._call("flush", None, max_length)

    @property
    def eof(self) -> bool:
        return self._child.flag("eof")

    @property
    def needs_input(self) -> bool:
        return self._child.flag("needs_input")

    @property
    def ends_clean(self) -> bool:
        return cast("bool", self._child.reported("ends_clean"))


class ChildStreamDecompressor(_KernelProxy):
    """``brotli.Decompressor`` in a child."""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        return self._call("decompress", data, max_length)

    @property
    def eof(self) -> bool:
        return self._child.flag("eof")

    @property
    def unused_data(self) -> bytes:
        return self._child.unused_data()

    @property
    def needs_input(self) -> bool:
        return self._child.flag("needs_input")


class ChildEndInputDecompressor(ChildStreamDecompressor):
    """``zip_legacy.Decompressor`` or ``ppmd.Decompressor`` in a child."""

    def end_input(self) -> None:
        self._call("end_input", None)


class ChildLzxDecompressor(_Counted):
    """``lzx.Decompressor`` in a child."""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        return self._call("decompress", data, max_length)

    def flush(self, max_length: int = -1) -> bytes:
        return self._call("flush", None, max_length)

    def set_output_size(self, output_size: int) -> None:
        self._call("set_output_size", None, output_size)

    @property
    def eof(self) -> bool:
        return self._child.flag("eof")

    @property
    def needs_input(self) -> bool:
        return self._child.flag("needs_input")

    @property
    def output_size(self) -> int | None:
        return cast("int | None", self._child.reported("output_size"))


class _ChildLzx:
    """``lzx.Decompressor`` the class: built with ``(window_bits, output_size=)``."""

    def __init__(self, kernels: ChildCodecs) -> None:
        self._kernels = kernels

    def __call__(
        self, window_bits: int, *, output_size: int | None = None
    ) -> ChildLzxDecompressor:
        child = self._kernels.build(
            "lzx.Decompressor", window_bits, output_size=output_size
        )
        return ChildLzxDecompressor(child)


class ChildBlockDecompress:
    """``lzo1x.decompress``, ``adc``'s, ``lzfse``'s, ``lzvn``'s or ``snappy``'s in a
    child: each call decodes one whole block, and nothing is left for the next.

    A call takes a child and gives it back, unless a lease holds this object
    (:meth:`hold`): then the child is kept for the next call until :meth:`close`. The
    data decides how many blocks there are, and taking a child costs far more than
    decoding a tiny block in it.
    """

    def __init__(self, kernel: str) -> None:
        self._kernel = kernel
        self._held = False
        # The children no call is using: more than one after calls from several
        # threads. A list's ``append`` and ``pop`` need no lock, which a fork could
        # leave taken.
        self._idle: list[DecoderChild] = []

    def hold(self) -> ChildBlockDecompress:
        """Keep the child between calls; the caller sees to :meth:`close`."""
        self._held = True
        return self

    def __call__(
        self, block: bytes, *, out_size: int | None = None, max_size: int | None = None
    ) -> bytes:
        child = self._take()
        try:
            out = child.call(self._kernel, block, (out_size, max_size))
        except BaseException:
            # Any error drops the child: a crash or an interrupt leaves it unusable, and
            # a refused block is rare, since callers stop at the first.
            child.close()
            raise
        self._idle.append(child)
        if not self._held:
            # Also when :meth:`close` ran in another thread during the call.
            self.close()
        return out

    def _take(self) -> DecoderChild:
        try:
            child = self._idle.pop()
        except IndexError:
            return _start(stateless=True)
        if child.takes_requests():
            return child
        # The child of the process this one was forked from.
        child.close()
        return _start(stateless=True)

    def close(self) -> None:
        """Give the kept children back. A later call works, and keeps none."""
        self._held = False
        while self._idle:
            try:
                child = self._idle.pop()
            except IndexError:
                return
            child.close()


class ChildCodecs:
    """The parts of ``archivey_speedups`` that :mod:`archivey.internal.kernels.rust` uses, with
    each kernel object, and each block decoder, in a decoder child of its own, from the
    pool."""

    CodecError = ChildCodecError
    CorruptDataError = ChildCorruptDataError
    TruncatedDataError = ChildTruncatedDataError
    UnsupportedDataError = ChildUnsupportedDataError

    def __init__(self, kernels: Mapping[str, int]) -> None:
        self.KERNELS = kernels
        self.filters = SimpleNamespace(
            Arm64Decoder=lambda start: ChildBranchDecoder(
                self.build("filters.Arm64Decoder", start)
            ),
            RiscvDecoder=lambda start: ChildBranchDecoder(
                self.build("filters.RiscvDecoder", start)
            ),
        )
        self.lzw = SimpleNamespace(
            Decompressor=lambda **kwargs: ChildLzwDecompressor(
                self.build("lzw.Decompressor", **kwargs)
            )
        )
        self.lzx = SimpleNamespace(Decompressor=_ChildLzx(self))
        self.lzh = SimpleNamespace(
            Decompressor=lambda method, size: ChildLzhDecompressor(
                self.build("lzh.Decompressor", method, size)
            )
        )
        self.zip_legacy = SimpleNamespace(
            Decompressor=lambda method, size, flags=0: ChildEndInputDecompressor(
                self.build("zip_legacy.Decompressor", method, size, flags)
            )
        )
        self.brotli = SimpleNamespace(
            Decompressor=lambda: ChildStreamDecompressor(
                self.build("brotli.Decompressor")
            )
        )
        self.ppmd = SimpleNamespace(
            Decompressor=lambda *args, **kwargs: ChildEndInputDecompressor(
                self.build("ppmd.Decompressor", *args, **kwargs)
            )
        )
        self.lzo1x = SimpleNamespace(decompress=ChildBlockDecompress("lzo1x"))
        self.adc = SimpleNamespace(decompress=ChildBlockDecompress("adc"))
        self.snappy = SimpleNamespace(decompress=ChildBlockDecompress("snappy"))
        self.lzfse = SimpleNamespace(decompress=ChildBlockDecompress("lzfse"))
        self.lzvn = SimpleNamespace(decompress=ChildBlockDecompress("lzvn"))

    def build(self, name: str, *args: object, **kwargs: object) -> DecoderChild:
        """A child holding the kernel object ``name`` built from the arguments."""
        child = _start()
        try:
            child.call("build", None, (name, list(args), kwargs))
        except BaseException:
            child.close()
            raise
        return child


# The child's ``KERNELS`` once read: every child imports the same installed package.
_table: list[dict[str, int]] = []


def open_kernels(excluded: LibrariesOff) -> ChildCodecs | None:
    """archivey-speedups in decoder children, or ``None`` when the call's policy turns it
    off (``excluded``), it is not installed, or no child can start or import it.

    A failure is remembered for the rest of the process, whatever its cause (no
    interpreter, a refused start, an import that fails in the child): without that,
    every stream built would start a child only to see it fail, one per CAB folder or
    SquashFS block. An import failure is recorded on ``deps.archivey_speedups`` and
    logged once at WARNING, as for compress-utils; the others once at DEBUG."""
    if OptionalLibrary.ARCHIVEY_SPEEDUPS in excluded:
        return None
    if not deps.archivey_speedups.available():
        return None
    if not _table:
        if _failed or deps.archivey_speedups.child_import_failed:
            return None
        table = _read_table()
        if table is None:
            return None
        _table.append(table)
    return ChildCodecs(_table[0])


def _read_table() -> dict[str, int] | None:
    """``KERNELS`` as a child reads it, or ``None`` when no child can run the package.
    The child goes back to the pool, so the first kernel object takes it."""
    reason = decoder_child_unavailable_reason(_CODEC)
    if reason is not None:
        _no_child(reason)
        return None
    try:
        child = DecoderChild(_CODEC, known=_ERRORS)
    except DecoderChildImportError as exc:
        _failed.append(str(exc))
        deps.archivey_speedups.failed_in_child(exc)
        return None
    except DecoderChildStartError as exc:
        _no_child(str(exc))
        return None
    try:
        child.call("kernels", None)
        table = child.result
    except Exception as exc:  # noqa: BLE001 - any failure here means no usable child
        _no_child(str(exc))
        return None
    finally:
        child.close()
    if not isinstance(table, dict):
        _no_child(f"the decoder process reported KERNELS as {table!r}")
        return None
    return cast("dict[str, int]", table)


# Why no child could run archivey-speedups, once one failed (see :func:`open_kernels`).
_failed: list[str] = []


def no_child_error(name: str) -> ResourceUnavailableError:
    """The error for ``name`` data that archivey-speedups could decode in this process,
    under a ``process_isolation`` that asks for a child, when none can run it."""
    why = (
        _failed[-1]
        if _failed
        else decoder_child_unavailable_reason(name) or "it cannot be started"
    )
    return isolation_error(f"No decoder process for {name}: {why}")


def _no_child(reason: str) -> None:
    _failed.append(reason)
    logs.streams.debug(
        "archivey-speedups cannot run in a decoder process (%s), so archivey uses its "
        "Python decoders",
        reason,
    )
