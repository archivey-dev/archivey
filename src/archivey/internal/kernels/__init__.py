"""archivey's decoding kernels, each with one API whichever decoder runs.

archivey-speedups (the optional Rust package) has fast versions of some of archivey's
Python decoders. Each kernel here is one ``archivey_speedups`` module: a call site asks
for it with the call's excluded libraries and isolation, and gets a namespace with that
module's classes and functions. They are the package's when it is installed, current
and allowed (:mod:`~archivey.internal.kernels._select`), wrapped to raise archivey's
errors (:mod:`~archivey.internal.kernels.rust`), and otherwise the Python twins
(:mod:`~archivey.internal.kernels.python`), which have the same API. The two give the
same bytes and raise the same errors (the package's parity tests compare them), so a
call site does not know which runs: the choice changes speed only. ``library`` is
archivey-speedups when the package decodes, else ``None``, for a call site that records
its backend (LZO does).

Under ``ProcessIsolation.NATIVE_DECODERS`` (``isolated``) a decoding kernel runs in a
decoder child, or as its Python twin when no child can run it; BCJ2 is not run there
yet, so its twin decodes. CRC-16/ARC and ZipCrypto run in this process under every
setting, as checksums and AES do.

Design: openspec change ``rust-codecs-package``, D4 and D5.
"""

from __future__ import annotations

import functools
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, get_args

from archivey.internal.excluded_libraries import LibrariesOff
from archivey.internal.kernels._select import (
    caused_by_panic,
    decoding_kernels,
    is_panic,
    kernels,
    panic_of,
)
from archivey.internal.kernels.child import ChildBlockDecompress
from archivey.internal.overrides import override
from archivey.speedups import (
    BlockDecompress,
    Crc16,
    Crc32c,
    LzhDecompressor,
    LzhFactory,
    LzwDecompressor,
    LzwFactory,
    LzxDecompressor,
    LzxFactory,
    SpeedupName,
    ZipLegacyDecompressor,
    ZipLegacyFactory,
)
from archivey.types import CompressionAlgorithm, OptionalLibrary

if TYPE_CHECKING:
    from archivey.formats import Decompressor
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.native_codec import NativeTarget
    from archivey.internal.resource_usage import ResourceUsageRecorder

__all__ = [
    "AppleLz",
    "Bcj2",
    "Bcj2Decompressor",
    "Bcj2Factory",
    "BlockDecompress",
    "BranchDecoder",
    "BranchFactory",
    "Crc16",
    "Crc32c",
    "Filters",
    "KernelLease",
    "Lzh",
    "LzhDecompressor",
    "LzhFactory",
    "Lzo1x",
    "LzwDecompressor",
    "LzwFactory",
    "Lzx",
    "LzxDecompressor",
    "LzxFactory",
    "PpmdFactory",
    "Readable",
    "ZipCrypto",
    "ZipCryptoDecryptor",
    "ZipCryptoFactory",
    "ZipLegacy",
    "ZipLegacyDecompressor",
    "ZipLegacyFactory",
    "adc",
    "bcj2",
    "brotli",
    "caused_by_panic",
    "crc16_arc",
    "crc32c",
    "filters",
    "for_plugin",
    "is_panic",
    "lzfse",
    "lzh",
    "lzo1x",
    "lzvn",
    "lzw",
    "lzx",
    "panic_of",
    "ppmd",
    "zip_legacy",
    "zipcrypto",
]

Buffer = bytes | bytearray | memoryview

_CODECS = OptionalLibrary.ARCHIVEY_SPEEDUPS


# ── The API ───────────────────────────────────────────────────────────────────────────


class Readable(Protocol):
    """An input stream of BCJ2: ``read(n)`` returns at most ``n`` bytes."""

    def read(self, n: int, /) -> Buffer: ...


class ZipCryptoDecryptor(Protocol):
    """``zip.zipcrypto.Decryptor(password)``: the ZipCrypto key state."""

    def decrypt(self, data: Buffer, /) -> bytes: ...

    def copy(self) -> ZipCryptoDecryptor: ...

    @property
    def total_in(self) -> int: ...


class BranchDecoder(Protocol):
    """``filters.Arm64Decoder(start_offset=0)`` or ``RiscvDecoder``: one stream through
    a branch filter. :meth:`decode` returns the decoded prefix of everything fed so far,
    holding back the start of an instruction the chunk cut off (at most 3 bytes for
    ARM64, 7 for RISC-V); :meth:`flush` returns those bytes unchanged."""

    def decode(self, data: Buffer, /) -> bytes: ...

    def flush(self) -> bytes: ...

    @property
    def total_in(self) -> int: ...

    @property
    def total_out(self) -> int: ...


class Bcj2Decompressor(Protocol):
    """``bcj2.Decompressor(main, call, jump, rc, *, out_size)``: 7-Zip's BCJ2 over its
    four input streams, read with :meth:`read`."""

    def read(self, max_length: int = -1) -> bytes: ...

    @property
    def eof(self) -> bool: ...

    @property
    def out_size(self) -> int: ...

    @property
    def decoded(self) -> int: ...

    @property
    def total_in(self) -> tuple[int, int, int, int]: ...

    @property
    def total_out(self) -> int: ...


# The constructors, with the package's signatures.


class ZipCryptoFactory(Protocol):
    def __call__(self, password: Buffer) -> ZipCryptoDecryptor: ...


class BranchFactory(Protocol):
    def __call__(self, start_offset: int = 0) -> BranchDecoder: ...


class PpmdFactory(Protocol):
    """``variant`` 7 is 7z's PPMd7, which needs ``size``; 8 is ZIP's PPMd8."""

    def __call__(
        self,
        variant: int,
        order: int,
        mem_size: int,
        *,
        restore_method: int = 0,
        size: int | None = None,
    ) -> Decompressor: ...


class Bcj2Factory(Protocol):
    def __call__(
        self,
        main: Readable,
        call: Readable,
        jump: Readable,
        rc: Readable,
        *,
        out_size: int,
    ) -> Bcj2Decompressor: ...


@dataclass(frozen=True, slots=True)
class ZipCrypto:
    """``archivey_speedups.zipcrypto``."""

    Decryptor: ZipCryptoFactory
    library: OptionalLibrary | None


@dataclass(frozen=True, slots=True)
class Filters:
    """``archivey_speedups.filters``."""

    Arm64Decoder: BranchFactory
    RiscvDecoder: BranchFactory
    # Each filter is its own kernel, so each has its own ``library``.
    arm64_library: OptionalLibrary | None
    riscv_library: OptionalLibrary | None


@dataclass(frozen=True, slots=True)
class Lzo1x:
    """``archivey_speedups.lzo1x``."""

    decompress: BlockDecompress
    library: OptionalLibrary | None


@dataclass(frozen=True, slots=True)
class AppleLz:
    """``archivey_speedups.adc``, ``archivey_speedups.lzfse`` or
    ``archivey_speedups.lzvn``: a one-shot ``decompress`` with ``lzo1x.decompress``'s
    shape."""

    decompress: BlockDecompress
    library: OptionalLibrary | None


@dataclass(frozen=True, slots=True)
class Lzh:
    """``archivey_speedups.lzh``."""

    Decompressor: LzhFactory
    library: OptionalLibrary | None


@dataclass(frozen=True, slots=True)
class ZipLegacy:
    """``archivey_speedups.zip_legacy``."""

    Decompressor: ZipLegacyFactory
    library: OptionalLibrary | None


@dataclass(frozen=True, slots=True)
class Lzx:
    """``archivey_speedups.lzx``."""

    Decompressor: LzxFactory
    library: OptionalLibrary | None


@dataclass(frozen=True, slots=True)
class Bcj2:
    """``archivey_speedups.bcj2``."""

    Decompressor: Bcj2Factory
    library: OptionalLibrary | None


# ── The switch ────────────────────────────────────────────────────────────────────────


def _bind(cls: Callable[..., Any], module: object) -> Any:
    """``cls`` with the package module (or its stand-in) as its first argument. Its
    signature, for the reader and ``inspect``, is the rest of ``cls``'s: the
    namespace field's type gives it to the type checker."""
    return functools.partial(cls, module)


def crc16_arc(excluded: LibrariesOff) -> Crc16 | None:
    """``crc16_arc``: the package's when it is installed and ``excluded`` leaves it
    on, else ``None``. Its Python twin lives with the LHA reader, which leaves core
    (:func:`archivey.internal.backends.lha_reader.crc16_arc`), so core never loads
    it: the reader calls its own when this is ``None``."""
    module = kernels("crc16_arc", excluded)
    if module is None:
        return None
    from archivey.internal.kernels import rust

    return rust.crc16_arc(module)


def crc32c(excluded: LibrariesOff) -> Crc32c | None:
    """``crc32c``: the package's when it is installed and ``excluded`` leaves it on,
    else ``None``. Snappy's reader has the Python one, and leaves core with it."""
    module = kernels("crc32c", excluded)
    if module is None:
        return None
    from archivey.internal.kernels import rust

    return rust.crc32c(module)


def zipcrypto(excluded: LibrariesOff) -> ZipCrypto:
    """``zipcrypto``, in this process under every isolation setting."""
    module = kernels("zipcrypto", excluded)
    if module is None:
        from archivey.internal.kernels.python import zipcrypto as twin

        return ZipCrypto(Decryptor=twin.Decryptor, library=None)
    from archivey.internal.kernels import rust

    return ZipCrypto(Decryptor=_bind(rust.ZipCryptoDecryptor, module), library=_CODECS)


def filters(excluded: LibrariesOff, *, isolated: bool) -> Filters:
    """``filters`` (ARM64 and RISC-V). The two filters are separate kernels, so each
    is the package's or the twin as its own revision allows."""
    from archivey.internal.kernels import rust
    from archivey.internal.kernels.python import filters as twin

    arm64 = decoding_kernels("arm64", excluded, isolated=isolated)
    riscv = decoding_kernels("riscv", excluded, isolated=isolated)
    return Filters(
        Arm64Decoder=twin.Arm64Decoder
        if arm64 is None
        else _bind(rust.Arm64Decoder, arm64),
        RiscvDecoder=twin.RiscvDecoder
        if riscv is None
        else _bind(rust.RiscvDecoder, riscv),
        arm64_library=None if arm64 is None else _CODECS,
        riscv_library=None if riscv is None else _CODECS,
    )


def lzo1x(excluded: LibrariesOff, *, isolated: bool) -> Lzo1x:
    """``lzo1x``. Under ``isolated`` each block decodes in a decoder child. LZO's call
    site takes only the package from here: compress-utils comes between it and the
    Python decoder (design question 11), which the call site calls directly."""
    module = decoding_kernels("lzo1x", excluded, isolated=isolated)
    if module is None:
        from archivey.internal.kernels.python import lzo1x as twin

        return Lzo1x(decompress=twin.decompress, library=None)
    from archivey.internal.kernels import rust

    return Lzo1x(decompress=rust.lzo1x_decompress(module), library=_CODECS)


def lzw(excluded: LibrariesOff, *, isolated: bool) -> LzwFactory | None:
    """``lzw.Decompressor`` (Unix ``compress``), or ``None`` when the package's cannot
    run. Its Python twin lives with the ``.Z`` codec, which leaves core
    (:mod:`archivey.internal.streams.codecs.unix_compress_decoder`), so core never
    loads it: the codec calls its own when this is ``None``."""
    module = decoding_kernels("lzw", excluded, isolated=isolated)
    if module is None:
        return None
    from archivey.internal.kernels import rust

    return _bind(rust.LzwDecompressor, module)


def zip_legacy(excluded: LibrariesOff, *, isolated: bool) -> ZipLegacy:
    """``zip_legacy`` (ZIP's Shrink, Reduce, Implode and DCL Implode)."""
    module = decoding_kernels("zip_legacy", excluded, isolated=isolated)
    if module is None:
        from archivey.internal.kernels.python import zip_legacy as twin

        return ZipLegacy(Decompressor=twin.Decompressor, library=None)
    from archivey.internal.kernels import rust

    return ZipLegacy(
        Decompressor=_bind(rust.ZipLegacyDecompressor, module), library=_CODECS
    )


def ppmd(excluded: LibrariesOff, *, isolated: bool) -> PpmdFactory | None:
    """``ppmd.Decompressor`` (7z's PPMd7 and ZIP's PPMd8), or ``None`` when the
    package's cannot run. It has no Python twin: the codec decodes with pyppmd then
    (``codecs/ppmd_codec.py``)."""
    module = decoding_kernels("ppmd", excluded, isolated=isolated)
    if module is None:
        return None
    from archivey.internal.kernels import rust

    return _bind(rust.PpmdDecompressor, module)


def brotli(excluded: LibrariesOff, *, isolated: bool) -> bool:
    """Whether ``brotli.Decompressor`` can run. It has no Python twin: Brotli's codec, a
    plugin's, asks for it with ``CodecCall.speedup`` and decodes with the ``brotli``
    package otherwise."""
    return decoding_kernels("brotli", excluded, isolated=isolated) is not None


def lzh(excluded: LibrariesOff, *, isolated: bool) -> Lzh:
    """``lzh`` (every LHA and ARJ method archivey decodes)."""
    module = decoding_kernels("lzh", excluded, isolated=isolated)
    if module is None:
        from archivey.internal.kernels.python import lzh as twin

        return Lzh(Decompressor=twin.Decompressor, library=None)
    from archivey.internal.kernels import rust

    return Lzh(Decompressor=_bind(rust.LzhDecompressor, module), library=_CODECS)


def lzx(excluded: LibrariesOff, *, isolated: bool) -> Lzx:
    """``lzx`` (CAB's LZX)."""
    module = decoding_kernels("lzx", excluded, isolated=isolated)
    if module is None:
        from archivey.internal.kernels.python import lzx as twin

        return Lzx(Decompressor=twin.Decompressor, library=None)
    from archivey.internal.kernels import rust

    return Lzx(Decompressor=_bind(rust.LzxDecompressor, module), library=_CODECS)


def bcj2(excluded: LibrariesOff, *, isolated: bool) -> Bcj2:
    """``bcj2`` (7-Zip's four-stream x86 filter). Under ``isolated`` the twin
    decodes, until the decoder child can carry BCJ2's four inputs."""
    module = None if isolated else kernels("bcj2", excluded)
    if module is None:
        from archivey.internal.kernels.python import bcj2 as twin

        return Bcj2(Decompressor=twin.Decompressor, library=None)
    from archivey.internal.kernels import rust

    return Bcj2(Decompressor=_bind(rust.Bcj2Decompressor, module), library=_CODECS)


def adc(excluded: LibrariesOff, *, isolated: bool) -> AppleLz:
    """``adc`` (Apple Data Compression, in old DMG runs). Under ``isolated`` each run
    decodes in a decoder child."""
    return _apple_lz("adc", excluded, isolated=isolated)


def lzfse(excluded: LibrariesOff, *, isolated: bool) -> AppleLz:
    """``lzfse`` (Apple's LZFSE, in DMG runs). Under ``isolated`` each stream decodes
    in a decoder child."""
    return _apple_lz("lzfse", excluded, isolated=isolated)


def lzvn(excluded: LibrariesOff, *, isolated: bool) -> AppleLz:
    """``lzvn`` (raw LZVN, in HFS+ compressed files). Under ``isolated`` each chunk
    decodes in a decoder child."""
    return _apple_lz("lzvn", excluded, isolated=isolated)


AppleLzName = Literal["adc", "lzfse", "lzvn"]


def _apple_lz(
    kernel: AppleLzName,
    excluded: LibrariesOff,
    *,
    isolated: bool,
) -> AppleLz:
    module = decoding_kernels(kernel, excluded, isolated=isolated)
    if module is None:
        from archivey.internal.kernels.python import (
            adc as adc_twin,
            lzfse as lzfse_twin,
            lzvn as lzvn_twin,
        )

        twin = {"adc": adc_twin, "lzfse": lzfse_twin, "lzvn": lzvn_twin}[kernel]
        return AppleLz(decompress=twin.decompress, library=None)
    from archivey.internal.kernels import rust

    return AppleLz(decompress=rust.block_decompress(module, kernel), library=_CODECS)


# ── The plugin helper ─────────────────────────────────────────────────────────────────


# Held only while a lease makes its set at its first object; see KernelLease.
_FIRST_OBJECT_LOCK = threading.Lock()


class KernelLease:
    """The kernel objects one plugin call site was handed (``ReaderContext.speedup``,
    ``CodecCall.speedup``), so that :meth:`release` gives back their decoder children
    when the reader or the stream closes, not when the collector frees them.

    It keeps weak references: an object the plugin drops is freed, and its child given
    back, as before (a native object's own ``close`` runs then too: the stand-in's
    finalizer). Every object made is kept, wherever it runs: :meth:`release` closes
    it, which gives back a decoder child, and runs a native object's own ``close``
    (``CodecCall.native``).
    The set is made at the first object, so a call site that makes none costs nothing;
    a lock shared by every lease makes it once when two threads make their first
    objects at once, so neither one's object is lost.
    """

    __slots__ = ("__weakref__", "_made")

    def __init__(self) -> None:
        self._made: weakref.WeakSet[Any] | None = None

    def track(self, factory: Callable[..., Any]) -> Callable[..., Any]:
        """``factory``, noting each object it makes."""

        @functools.wraps(factory)
        def make(*args: Any, **kwargs: Any) -> Any:
            return self.add(factory(*args, **kwargs))

        return make

    def add(self, made: Any) -> Any:
        """Note ``made``, and return it."""
        tracked = self._made
        if tracked is None:
            with _FIRST_OBJECT_LOCK:
                if self._made is None:
                    self._made = weakref.WeakSet()
                tracked = self._made
        tracked.add(made)
        return made

    def release(self) -> None:
        """Close every object still alive, giving back its decoder child. One close
        that raises (an interrupt included) does not stop the others: the first
        error is raised once all have run."""
        if self._made is None:
            return
        first: BaseException | None = None
        for made in list(self._made):
            self._made.discard(made)
            try:
                made.close()
            except BaseException as exc:  # noqa: BLE001 - raised after the loop
                if first is None:
                    first = exc
        if first is not None:
            raise first


class CallSpeedups:
    """What :meth:`archivey.formats.CodecCall.speedup`,
    :meth:`~archivey.formats.CodecCall.native` and
    :meth:`~archivey.formats.CodecCall.core_decompressor` need for one
    ``decompressor(call)``: the caller's excluded libraries and isolation (the
    setting, which ``native`` weighs against the handler's floor, and whether it is
    ``NATIVE_DECODERS``, which isolates every native decoder), the handler's native
    object (``native``, or ``None``), what core's decoders refuse and report to
    (``excluded_methods``, the usage record they note what they declare to, the
    ``collector``, and ``reported_checks``, the xz check IDs already reported for this
    data), and the lease of what it hands out. archivey passes it to the call it
    builds as the init-only argument
    ``CodecCall._speedups``, which ``__post_init__`` keeps on the instance, so a
    ``dataclasses.replace`` copy keeps the caller's policy and lease;
    :meth:`__reduce__` keeps the record picklable."""

    __slots__ = (
        "collector",
        "excluded",
        "excluded_methods",
        "isolated",
        "isolation",
        "label",
        "lease",
        "native",
        "reported_checks",
        "stream",
        "usage",
    )

    def __init__(
        self,
        excluded: LibrariesOff,
        *,
        usage: ResourceUsageRecorder | None = None,
        isolation: str = "KNOWN_CRASHES",
        native: NativeTarget | None = None,
        label: str = "",
        excluded_methods: frozenset[CompressionAlgorithm] = frozenset(),
        collector: DiagnosticCollector | None = None,
        reported_checks: set[int] | None = None,
        stream: object | None = None,
    ) -> None:
        self.excluded = excluded
        self.excluded_methods = excluded_methods
        self.collector = collector
        self.reported_checks = set() if reported_checks is None else reported_checks
        # Stands for the stream whose units one decode's decompressors read, so their
        # decoder children count them as one decoder (``DecoderChild``'s ``stream``).
        self.stream = object() if stream is None else stream
        # The stream's name, what ``backends_used`` says a speed-up was used for.
        self.label = label
        self.usage = usage
        # ``ProcessIsolation``'s member name, a plain string so this module imports
        # no config.
        self.isolation = isolation
        self.isolated = isolation == "NATIVE_DECODERS"
        self.native = native
        self.lease = KernelLease()

    def fresh(self) -> CallSpeedups:
        """The same policy with a lease of its own: for the next decompressor of one
        decode (``codec_adapter.HandlerCalls``)."""
        return CallSpeedups(
            self.excluded,
            usage=self.usage,
            isolation=self.isolation,
            native=self.native,
            label=self.label,
            excluded_methods=self.excluded_methods,
            collector=self.collector,
            reported_checks=self.reported_checks,
            stream=self.stream,
        )

    @override
    def __reduce__(self) -> tuple[Any, ...]:
        # A copy asks with the same policy and owns what it hands out itself. It
        # notes to no reader's usage record or diagnostics: those are the stream's, not
        # values.
        return (
            _call_speedups,
            (self.excluded, self.isolation, self.native, self.excluded_methods),
        )


def _call_speedups(
    excluded: LibrariesOff,
    isolation: str = "KNOWN_CRASHES",
    native: NativeTarget | None = None,
    excluded_methods: frozenset[CompressionAlgorithm] = frozenset(),
) -> CallSpeedups:
    return CallSpeedups(
        excluded,
        isolation=isolation,
        native=native,
        excluded_methods=excluded_methods,
    )


def speedups_of(call: object) -> CallSpeedups:
    """The :class:`CallSpeedups` of a :class:`~archivey.formats.CodecCall`. A call
    built by hand, as a plugin's own tests build one, gets the defaults, kept on it so
    its later asks share one lease."""
    state = call.__dict__.get("_speedups")  # set by ``CodecCall.__post_init__``
    if not isinstance(state, CallSpeedups):
        state = CallSpeedups(frozenset())
        object.__setattr__(call, "_speedups", state)
    return state


def for_plugin(
    name: SpeedupName,
    excluded: LibrariesOff,
    *,
    isolated: bool,
    lease: KernelLease,
    codec: bool = False,
) -> object | None:
    """The kernel ``name`` for a plugin, or ``None`` when its Python decoder must run:
    archivey-speedups is missing, too old for it, or excluded, or no decoder child can
    run it under ``isolated``. A :class:`~archivey.exceptions.PluginError` for a name
    that is not a :data:`~archivey.speedups.SpeedupName`, marked as the codec's own when
    ``codec`` is true."""
    if name not in get_args(SpeedupName):
        from archivey.exceptions import PluginError
        from archivey.internal.plugin_errors import codec_plugin_error
        from archivey.terminal import quoted

        names = ", ".join(quoted(n) for n in get_args(SpeedupName))
        message = f"no speedup is named {quoted(str(name))}; the speedups are {names}"
        raise codec_plugin_error(message) if codec else PluginError(message)
    # Every branch asks for the package alone and never loads a Python twin: the
    # twin of a plugin's kernel leaves core with the plugin, so core may not have it.
    if name == "crc16_arc":
        return crc16_arc(excluded)
    if name == "crc32c":
        return crc32c(excluded)
    if name == "lzw":
        make = lzw(excluded, isolated=isolated)
        return None if make is None else lease.track(make)
    module = decoding_kernels(name, excluded, isolated=isolated)
    if module is None:
        return None
    from archivey.internal.kernels import rust

    if name in ("lzo1x", "adc", "lzfse", "lzvn", "snappy"):
        decompress = getattr(module, name).decompress
        if isinstance(decompress, ChildBlockDecompress):
            # One child for all the blocks of the call site, not one for each.
            lease.add(decompress.hold())
        if name == "lzo1x":
            return rust.lzo1x_decompress(module)
        return rust.block_decompress(module, name)
    stream = {
        "brotli": rust.BrotliDecompressor,
        "lzh": rust.LzhDecompressor,
        "lzx": rust.LzxDecompressor,
        "zip_legacy": rust.ZipLegacyDecompressor,
    }[name]
    return lease.track(_bind(stream, module))
