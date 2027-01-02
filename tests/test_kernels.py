"""archivey-speedups kernels: when archivey uses one, and that the result is the same.

The selection rows (design D4, D5) run with a fake package, so they need nothing
installed. The read tests use the real package and skip without it.
"""

from __future__ import annotations

import base64
import dataclasses
import gc
import inspect
import io
import logging
import random
import struct
import subprocess
import sys
import traceback
import types
import weakref
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, ClassVar, Literal, NoReturn

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ArchiveyError,
    CorruptionError,
    DiagnosticCode,
    EncryptionError,
    FormatPolicy,
    PackageNotInstalledError,
    ResourceLimitError,
    StreamFormat,
    TruncatedError,
    UnsupportedFeatureError,
    format_availability,
    open_archive,
    open_stream,
)
from archivey.config import DecoderLimits, ProcessIsolation
from archivey.exceptions import ResourceUnavailableError
from archivey.formats import CodecCall
from archivey.internal import kernels
from archivey.internal.backends.zip import zipcrypto
from archivey.internal.config import StreamConfig
from archivey.internal.excluded_libraries import LibrariesOff
from archivey.internal.kernels import (
    CallSpeedups,
    _select,
    child as kernel_child,
    rust,
)
from archivey.internal.kernels.python import (
    filters as filters_twin,
    zipcrypto as zipcrypto_twin,
)
from archivey.internal.streams.codecs import (
    Codec,
    CodecParams,
    decoder_child,
    decoder_worker,
    deps,
    open_codec_stream,
    speedups,
)
from archivey.internal.streams.codecs.arm64_filter import FILTER_ARM64
from archivey.internal.streams.codecs.bcj2_filter import (
    _BLOCK as _BCJ2_BLOCK,
    Bcj2DecoderStream,
)
from archivey.internal.streams.codecs.decoder_child import (
    DecoderChild,
    DecoderChildStartError,
    rebuild_error,
)
from archivey.internal.streams.codecs.isolated import IN_PROCESS, ISOLATED, Natives
from archivey.internal.streams.codecs.lzma_filter_decoder import (
    branch_maker,
)
from archivey.internal.streams.codecs.riscv_filter import FILTER_RISCV
from archivey.speedups import LzwFactory
from archivey.types import FormatSupport, OptionalLibrary
from tests.bcj2_util import bcj2_encode
from tests.cab_util import CabFile, CabFolder, LzxEncoder, write_cab
from tests.conftest import CPYTHON, has_package, requires
from tests.lha_util import Member, archive
from tests.streams_util import (
    NonSeekableBytesIO,
    make_unix_compress,
    open_archive_or_pipe,
)
from tests.test_zip_native_codecs import _build_minimal_zip as build_minimal_zip
from tests.zipcrypto import build_stored_zipcrypto_zip, build_zipcrypto_zip

if has_package("archivey_dmg"):
    from archivey_dmg.adc_decoder import adc_decompress
    from archivey_dmg.lzfse_decoder import lzfse_decompress, lzvn_decompress
if has_package("archivey_compressors"):
    from archivey_compressors import lzop_codec
    from archivey_compressors.lzo_decoder import LzoError, lzo1x_decompress_python
if has_package("archivey_legacy_formats"):
    from archivey_legacy_formats import unix_compress_decoder as lzw_twin
    from archivey_legacy_formats.lzh_decoder import decompressor as lzh_decompressor
    from archivey_legacy_formats.unix_compress import UnixCompressDecompressor
    from archivey_legacy_formats.zip_methods_decoder import (
        decompressor as zip_legacy_decompressor,
    )

EXCLUDED = frozenset({OptionalLibrary.ARCHIVEY_SPEEDUPS})
TWIN_BRANCHES = (filters_twin.Arm64Decoder, filters_twin.RiscvDecoder)
OFF = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"archivey-speedups"}))
DMG_FIXTURES = Path(__file__).parent / "fixtures" / "external" / "dmg_hdiutil"
RISCV_7Z = Path(__file__).parent / "fixtures" / "sevenzip" / "riscv_lzma2.7z"
# 12 000 lines of text in lzop blocks, as tests/fixtures/external/lzop/README says.
LZOP_TEXT = Path(__file__).parent / "fixtures" / "external" / "lzop" / "text.txt.lzo"
# Python's LZO1X decoder: compress-utils, tried after archivey-speedups, is off too.
PYTHON_LZO = ArchiveyConfig(
    formats=FormatPolicy(exclude_libraries={"archivey-speedups", "compress_utils"})
)
LZOP_DATA = b"".join(b"line %d of the lzop fixture\n" % i for i in range(12000))


class PanicException(BaseException):
    """Stands in for PyO3's ``pyo3_runtime.PanicException``."""


PanicException.__module__ = "pyo3_runtime"


class _FakeDecryptor:
    """Stands in for ``archivey_speedups.zipcrypto.Decryptor``: Python's keys, recorded.

    With ``panic`` set, decrypting member data (anything but the 12-byte header)
    raises the fake panic; with ``panic_header`` set, decrypting the header does.
    ``calls`` counts ``decrypt`` and ``copy`` calls.
    """

    built: ClassVar[list[bytes]] = []
    panic: ClassVar[bool] = False
    panic_header: ClassVar[bool] = False
    calls: ClassVar[int] = 0

    def __init__(self, password: bytes, keys: zipcrypto_twin.Decryptor | None = None):
        if keys is None:
            type(self).built.append(password)
            keys = zipcrypto_twin.Decryptor(password)
        self._password = password
        self._keys = keys

    def copy(self) -> _FakeDecryptor:
        type(self).calls += 1
        return _FakeDecryptor(self._password, self._keys.copy())

    def decrypt(self, data: bytes) -> bytes:
        type(self).calls += 1
        header = len(data) == zipcrypto.ZIPCRYPTO_HEADER_LEN
        if self.panic_header if header else self.panic:
            raise PanicException("index out of bounds")
        return self._keys.decrypt(data)


class _FakeBranch:
    """Stands in for ``archivey_speedups.filters.Arm64Decoder`` and ``RiscvDecoder``:
    the Python filter, recorded. With ``panic`` set, decoding raises the fake panic."""

    built: ClassVar[list[int]] = []
    panic: ClassVar[bool] = False
    calls: ClassVar[int] = 0

    def __init__(self, start_offset: int = 0) -> None:
        type(self).built.append(start_offset)
        self._python = self.twin(start_offset)

    twin: ClassVar[type] = filters_twin.Arm64Decoder

    def decode(self, data: bytes) -> bytes:
        type(self).calls += 1
        if self.panic:
            raise PanicException("attempt to subtract with overflow")
        return self._python.decode(data)

    def flush(self) -> bytes:
        type(self).calls += 1
        return self._python.flush()


class _FakeArm64(_FakeBranch):
    twin = filters_twin.Arm64Decoder


class _FakeRiscv(_FakeBranch):
    twin = filters_twin.RiscvDecoder


class _FakeLzw:
    """Stands in for ``archivey_speedups.lzw.Decompressor``: records that it was built,
    and panics on the first ``decompress``."""

    built: ClassVar[int] = 0
    needs_input = True
    eof = False
    header_params = None
    nine_bit_widens = None
    truncation = None
    clear_offsets: ClassVar[list[tuple[int, int]]] = []

    def __init__(self, **kwargs: object) -> None:
        type(self).built += 1

    calls: ClassVar[int] = 0

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        type(self).calls += 1
        raise PanicException("index out of bounds")

    def flush(self, max_length: int = -1) -> bytes:
        type(self).calls += 1
        return b""


class _FakeLzo1x:
    """Stands in for ``archivey_speedups.lzo1x``: Python's decoder, with the kernel's
    ``max_size`` contract, recorded. With ``panic`` set, decoding raises the fake
    panic."""

    calls: ClassVar[list[int]] = []
    panic: ClassVar[bool] = False
    error: ClassVar[type[Exception]] = ValueError

    @classmethod
    def decompress(cls, data: bytes, *, max_size: int) -> bytes:
        cls.calls.append(max_size)
        if cls.panic:
            raise PanicException("slice index out of range")
        try:
            return lzo1x_decompress_python(data, max_size)
        except LzoError as exc:
            raise cls.error(str(exc)) from None


def _fake(monkeypatch: pytest.MonkeyPatch, **kernels: int) -> types.SimpleNamespace:
    """Install a fake ``archivey_speedups`` whose ``KERNELS`` is ``kernels``."""

    def crc16_arc(data: bytes, value: int = 0) -> int:
        raise PanicException("index out of bounds")

    monkeypatch.setattr(_FakeDecryptor, "built", [])
    monkeypatch.setattr(_FakeDecryptor, "panic", False)
    monkeypatch.setattr(_FakeBranch, "built", [])
    monkeypatch.setattr(_FakeBranch, "panic", False)
    monkeypatch.setattr(_FakeLzw, "built", 0)
    monkeypatch.setattr(_FakeLzw, "calls", 0)
    monkeypatch.setattr(_FakeBranch, "calls", 0)
    monkeypatch.setattr(_FakeDecryptor, "panic_header", False)
    monkeypatch.setattr(_FakeDecryptor, "calls", 0)
    monkeypatch.setattr(_FakeLzo1x, "calls", [])
    monkeypatch.setattr(_FakeLzo1x, "panic", False)
    codec_error = type("CodecError", (ValueError,), {})
    corrupt_error = type("CorruptDataError", (codec_error,), {})
    monkeypatch.setattr(_FakeLzo1x, "error", corrupt_error)
    module = types.SimpleNamespace(
        KERNELS=kernels,
        crc16_arc=crc16_arc,
        zipcrypto=types.SimpleNamespace(Decryptor=_FakeDecryptor),
        filters=types.SimpleNamespace(Arm64Decoder=_FakeArm64, RiscvDecoder=_FakeRiscv),
        lzw=types.SimpleNamespace(Decompressor=_FakeLzw),
        lzo1x=_FakeLzo1x,
        CodecError=codec_error,
        TruncatedDataError=type("TruncatedDataError", (ValueError,), {}),
        CorruptDataError=corrupt_error,
        UnsupportedDataError=type("UnsupportedDataError", (ValueError,), {}),
    )
    package = deps.LazyOptional(OptionalLibrary.ARCHIVEY_SPEEDUPS, present=True)
    package._module = module  # type: ignore[assignment]
    monkeypatch.setattr(deps, "archivey_speedups", package)
    # The real one looks for a file, which the fake has none of.
    monkeypatch.setattr(
        speedups,
        "speedups_can_decode",
        lambda kernel, excluded: package.name not in excluded and kernel in kernels,
    )
    monkeypatch.setattr(_select, "_too_old_logged", set())
    return module


def _child_kernels(monkeypatch: pytest.MonkeyPatch, module: object) -> list[frozenset]:
    """Make ``kernel_child.open_kernels``, the kernels run in a decoder child under
    ``NATIVE_DECODERS``, return ``module`` (``None``: no child can run them). Returns
    the ``excluded`` sets it was called with."""
    calls: list[frozenset] = []

    def open_kernels(excluded: frozenset) -> object:
        calls.append(excluded)
        return module

    monkeypatch.setattr(kernel_child, "open_kernels", open_kernels)
    return calls


# ── Selection ─────────────────────────────────────────────────────────────────────────


def test_an_absent_package_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        deps,
        "archivey_speedups",
        deps.LazyOptional(OptionalLibrary.ARCHIVEY_SPEEDUPS, present=False),
    )
    assert _select.kernels("crc16_arc", frozenset()) is None
    assert kernels.crc16_arc(frozenset()) is None


def test_an_excluded_package_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, crc16_arc=1)
    assert _select.kernels("crc16_arc", EXCLUDED) is None
    assert kernels.crc16_arc(EXCLUDED) is None


def test_a_current_kernel_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _fake(monkeypatch, crc16_arc=1, zipcrypto=2)
    assert _select.kernels("crc16_arc", frozenset()) is module
    assert _select.kernels("zipcrypto", frozenset()) is module  # newer is fine


@pytest.mark.parametrize("kernels", [{}, {"crc16_arc": 0}, {"crc16_arc": "1"}])
def test_an_old_or_missing_kernel_is_not_used_and_logged_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kernels: dict[str, object],
) -> None:
    _fake(monkeypatch, **kernels)  # type: ignore[arg-type]
    with caplog.at_level(logging.DEBUG, logger="archivey.streams"):
        assert _select.kernels("crc16_arc", frozenset()) is None
        assert _select.kernels("crc16_arc", frozenset()) is None
    logged = [r for r in caplog.records if "'crc16_arc' kernel revision" in r.message]
    assert len(logged) == 1
    assert "needs 1 or newer" in logged[0].message


def test_a_panic_reaches_the_caller_as_corruption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(monkeypatch, crc16_arc=1)
    crc = kernels.crc16_arc(frozenset())
    assert crc is not None
    with pytest.raises(CorruptionError, match="CRC-16 decoder failed") as info:
        crc(b"abc", 0)
    assert isinstance(info.value.__cause__, PanicException)


def _assert_raised_again(again: BaseException, first: BaseException) -> None:
    """``again`` is ``first`` raised again by a latch: a new copy, never the kept
    instance, with its type, message and panic cause."""
    assert again is not first
    assert (type(again), str(again)) == (type(first), str(first))
    assert type(again.__cause__) is type(first.__cause__)
    assert kernels.caused_by_panic(again)


class _Latched:
    """A wrapper of a kernel object, as ``rust.py``'s, whose call panics."""

    def __init__(self, panic: type[BaseException]) -> None:
        self._latch = _select.Latch("lzw")
        self._panic = panic

    def call(self) -> None:
        with self._latch.guard():
            raise self._panic("index out of bounds")


@pytest.mark.parametrize(
    "panic",
    [PanicException, kernel_child.ChildPanic],
    ids=["in-process", "child"],
)
def test_a_latch_raises_a_fresh_copy_each_time(panic: type[BaseException]) -> None:
    """A latched failure is raised again as a new copy, still caused by the panic,
    and holds no frame: the wrapper goes with its last reference, with no garbage
    collection (``kept_errors``)."""
    wrapper = _Latched(panic)
    ref = weakref.ref(wrapper)
    raised: list[tuple[int, bool]] = []
    gc.disable()
    try:
        for _ in range(3):
            try:
                wrapper.call()
            except CorruptionError as exc:
                frames = len(list(traceback.walk_tb(exc.__traceback__)))
                raised.append((frames, kernels.caused_by_panic(exc)))
                del exc
        del wrapper
        if not CPYTHON:
            # PyPy frees nothing without a collection; the wrapper must still go
            # with one, so no raised copy keeps it alive.
            gc.collect()
        alive = ref() is not None
    finally:
        gc.enable()
    assert not alive
    assert all(by_panic for _, by_panic in raised)
    # A raise again does not add its frames to an earlier raise's traceback.
    assert raised[1][0] == raised[2][0]


class _CodecWrapper:
    """A wrapper whose call goes through ``rust.py``'s guards and raises a new
    ``error``: the package's data error, or a panic. (A raised instance the wrapper
    held would tie it to the raising frame by itself.)"""

    def __init__(self, error: type[BaseException]) -> None:
        self._latch = _select.Latch("lzw")
        self._module = types.SimpleNamespace(
            TruncatedDataError=_PackageTruncated,
            CorruptDataError=_PackageCorrupt,
            UnsupportedDataError=_PackageUnsupported,
        )
        self._error = error

    def latched(self) -> None:
        with self._latch.guard(), _select.codec_errors(self._module, "lzw"):
            raise self._error("failed")

    def unlatched(self) -> None:
        with _select.panic_to_corruption("CRC-16"):
            raise self._error("failed")


class _PackageTruncated(ValueError):
    pass


class _PackageCorrupt(ValueError):
    pass


class _PackageUnsupported(ValueError):
    pass


@pytest.mark.parametrize(
    ("error", "method"),
    [
        (_PackageCorrupt, "latched"),
        (_PackageTruncated, "latched"),
        (PanicException, "latched"),
        (PanicException, "unlatched"),
    ],
    ids=["data-error", "truncated", "panic", "panic-unlatched"],
)
@pytest.mark.skipif(not CPYTHON, reason="PyPy frees nothing without a collection")
def test_a_guarded_call_s_error_leaves_no_reference_cycle(
    error: type[BaseException], method: str
) -> None:
    """An error raised through the guards frees the wrapper with its last reference,
    with no garbage collection. A generator context manager that raises a new error
    in place of the one thrown into it does not: on CPython 3.12 the thrown error's
    traceback holds the generator's frame, whose ``f_back`` is contextlib's
    ``__exit__`` frame, which holds the thrown error."""
    wrapper = _CodecWrapper(error)
    ref = weakref.ref(wrapper)
    gc.disable()
    try:
        try:
            getattr(wrapper, method)()
        except ArchiveyError as exc:
            del exc
        del wrapper
        alive = ref() is not None
    finally:
        gc.enable()
    assert not alive


class _NestedLatched:
    """A wrapper whose call raises a ``CorruptionError`` caused by another that a
    panic caused, as a BCJ2 input callback can."""

    def __init__(self) -> None:
        self._latch = _select.Latch("bcj2")

    def call(self) -> None:
        with self._latch.guard():
            try:
                raise kernel_child.ChildPanic("index out of bounds")
            except kernel_child.ChildPanic as panic:
                try:
                    raise CorruptionError("inner") from panic
                except CorruptionError as inner:
                    raise CorruptionError("outer") from inner


def test_a_latch_keeps_a_panic_deeper_in_the_chain() -> None:
    wrapper = _NestedLatched()
    for _ in range(3):
        with pytest.raises(CorruptionError, match="outer") as info:
            wrapper.call()
        assert kernels.caused_by_panic(info.value)


@requires("archivey_legacy_formats")
def test_a_panic_in_an_lha_read_is_corruption(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, crc16_arc=1)
    raw = archive([Member(b"a.txt", b"hello")])
    with pytest.raises(CorruptionError, match="CRC-16 decoder failed"):
        open_archive(io.BytesIO(raw), format=ArchiveFormat("lha"))
    # The switch turns the kernel off: the Python CRC reads the same archive.
    with open_archive(
        io.BytesIO(raw), format=ArchiveFormat("lha"), config=OFF
    ) as reader:
        assert reader.read("a.txt") == b"hello"


@pytest.mark.parametrize("streaming", [False, True], ids=["seekable", "streaming"])
@pytest.mark.parametrize(
    "compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED], ids=["stored", "deflate"]
)
def test_zip_readers_use_the_kernel_unless_switched_off(
    monkeypatch: pytest.MonkeyPatch, streaming: bool, compression: int
) -> None:
    _fake(monkeypatch, zipcrypto=1)
    data = b"secret data " * 500
    raw = build_zipcrypto_zip(b"pw", b"a.txt", data, compression=compression)

    def read(config: ArchiveyConfig | None) -> bytes:
        with open_archive(
            io.BytesIO(raw), password=b"pw", config=config, streaming=streaming
        ) as reader:
            if streaming:
                for member, stream in reader.stream_members():
                    assert stream is not None
                    return stream.read()
            return reader.read("a.txt")
        raise AssertionError("no member")

    assert read(None) == data
    assert _FakeDecryptor.built
    _FakeDecryptor.built.clear()
    assert read(OFF) == data
    assert _FakeDecryptor.built == []


def test_zip_candidate_passwords_use_the_kernel_unless_switched_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(monkeypatch, zipcrypto=1)
    raw = build_stored_zipcrypto_zip([(b"right", b"a.txt", b"payload " * 1000)])
    for config, used in ((None, True), (OFF, False)):
        _FakeDecryptor.built.clear()
        with open_archive(
            io.BytesIO(raw), password=[b"wrong1", b"right"], config=config
        ) as reader:
            assert reader.read("a.txt") == b"payload " * 1000
        assert bool(_FakeDecryptor.built) is used


@pytest.mark.parametrize(
    "passwords", [b"pw", [b"wrong1", b"pw"]], ids=["one-password", "candidates"]
)
@pytest.mark.parametrize("streaming", [False, True], ids=["seekable", "streaming"])
def test_a_panic_in_a_zipcrypto_read_is_corruption(
    monkeypatch: pytest.MonkeyPatch, streaming: bool, passwords: object
) -> None:
    """A panic while decrypting member data is a ``CorruptionError`` naming the
    kernel, not a wrong-password error: no key can make the cipher panic. With
    candidate passwords, the read does not move on to the next one."""
    _fake(monkeypatch, zipcrypto=1)
    _FakeDecryptor.panic = True
    raw = build_zipcrypto_zip(
        b"pw", b"a.txt", b"x" * 5000, compression=zipfile.ZIP_DEFLATED
    )
    with (
        pytest.raises(CorruptionError, match="ZipCrypto decoder failed") as info,
        open_archive(
            io.BytesIO(raw), password=passwords, streaming=streaming
        ) as reader,
    ):
        for _member, stream in reader.stream_members():
            assert stream is not None
            stream.read()
    assert not isinstance(info.value, EncryptionError)
    assert isinstance(info.value.__cause__, PanicException)
    # The switch turns the kernel off: Python's keys read the same archive.
    with open_archive(io.BytesIO(raw), password=b"pw", config=OFF) as reader:
        assert reader.read("a.txt") == b"x" * 5000


@pytest.mark.parametrize(
    ("filter_id", "kernel"), [(FILTER_ARM64, "arm64"), (FILTER_RISCV, "riscv")]
)
def test_branch_filters_use_the_kernel_unless_switched_off_or_no_child(
    monkeypatch: pytest.MonkeyPatch, filter_id: int, kernel: str
) -> None:
    module = _fake(monkeypatch, **{kernel: 1})

    def built(excluded: frozenset[OptionalLibrary], *, isolated: bool) -> object:
        make = branch_maker(
            filter_id,
            0x1000,
            excluded=excluded,
            natives=ISOLATED if isolated else IN_PROCESS,
        )
        assert make is not None
        return make()

    assert isinstance(built(frozenset(), isolated=False), rust.BranchDecoder)
    assert _FakeBranch.built == [0x1000]
    assert isinstance(built(EXCLUDED, isolated=False), TWIN_BRANCHES)
    # Under NATIVE_DECODERS: the decoder child's kernel, else the Python filter.
    _child_kernels(monkeypatch, None)
    assert isinstance(built(frozenset(), isolated=True), TWIN_BRANCHES)
    _child_kernels(monkeypatch, module)
    assert isinstance(built(frozenset(), isolated=True), rust.BranchDecoder)
    assert _FakeBranch.built == [0x1000, 0x1000]


def test_an_old_branch_kernel_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, arm64=0, riscv=1)
    make = branch_maker(FILTER_ARM64, 0, excluded=frozenset(), natives=IN_PROCESS)
    assert make is not None
    assert isinstance(make(), TWIN_BRANCHES)
    assert branch_maker(0x03, 0, excluded=frozenset(), natives=IN_PROCESS) is None


def test_a_branch_filter_refuses_every_call_after_a_panic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(monkeypatch, arm64=1)
    make = branch_maker(FILTER_ARM64, 0, excluded=frozenset(), natives=IN_PROCESS)
    assert make is not None
    branch = make()
    assert branch.decode(b"\x00" * 8) == b"\x00" * 8
    _FakeBranch.panic = True
    with pytest.raises(CorruptionError, match="ARM64 decoder failed") as info:
        branch.decode(b"\x00" * 8)
    calls = _FakeBranch.calls
    for again in (branch.flush, lambda: branch.decode(b"\x00" * 8)):
        with pytest.raises(CorruptionError) as repeat:
            again()
        _assert_raised_again(repeat.value, info.value)
    assert _FakeBranch.calls == calls


def test_a_7z_riscv_read_uses_the_kernel_unless_switched_off_or_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(monkeypatch, riscv=1)
    isolated = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    results = []
    for config, used in ((None, True), (OFF, False), (isolated, False)):
        _FakeBranch.built.clear()
        with open_archive(RISCV_7Z, config=config) as reader:
            results.append([reader.read(m) for m in reader.members()])
        assert bool(_FakeBranch.built) is used
    assert results[0] == results[1] == results[2]


def test_a_panic_in_a_7z_riscv_read_is_corruption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(monkeypatch, riscv=1)
    _FakeBranch.panic = True
    with (
        pytest.raises(CorruptionError, match="RISC-V decoder failed") as info,
        open_archive(RISCV_7Z) as reader,
    ):
        for member in reader.members():
            reader.read(member)
    assert isinstance(info.value.__cause__, PanicException)
    with open_archive(RISCV_7Z, config=OFF) as reader:
        assert all(reader.read(m) for m in reader.members())


def test_lzw_uses_the_kernel_unless_switched_off_or_no_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _fake(monkeypatch, lzw=1)
    assert kernels.lzw(frozenset(), isolated=False) is not None
    assert kernels.lzw(EXCLUDED, isolated=False) is None
    _child_kernels(monkeypatch, None)
    assert kernels.lzw(frozenset(), isolated=True) is None
    calls = _child_kernels(monkeypatch, module)
    assert kernels.lzw(frozenset(), isolated=True) is not None
    assert kernels.lzw(EXCLUDED, isolated=True) is None
    assert calls == [frozenset()]
    _fake(monkeypatch, lzw=0)
    assert kernels.lzw(frozenset(), isolated=False) is None


def test_an_lzw_state_refuses_every_call_after_a_panic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(monkeypatch, lzw=1)
    make = kernels.lzw(frozenset(), isolated=False)
    assert make is not None
    d = make()
    with pytest.raises(CorruptionError, match="LZW decoder failed") as info:
        d.decompress(b"\x1f\x9d\x90abc")
    assert _FakeLzw.calls == 1
    for again in (d.flush, lambda: d.decompress(b"more")):
        with pytest.raises(CorruptionError) as repeat:
            again()
        _assert_raised_again(repeat.value, info.value)
    assert _FakeLzw.calls == 1


@requires("archivey_legacy_formats")
@requires("ncompress")
def test_a_panic_in_a_z_read_is_corruption(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, lzw=1)
    data = b"hello LZW " * 500
    raw = make_unix_compress(data)
    with (
        pytest.raises(CorruptionError, match="LZW decoder failed") as info,
        open_stream(io.BytesIO(raw), format=StreamFormat("Z")) as stream,
    ):
        stream.read()
    assert isinstance(info.value.__cause__, PanicException)
    assert _FakeLzw.built
    isolated = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    for config in (OFF, isolated):
        _FakeLzw.built = 0
        with open_stream(
            io.BytesIO(raw), format=StreamFormat("Z"), config=config
        ) as stream:
            assert stream.read() == data
        assert _FakeLzw.built == 0


def lzo1x_decompressor(
    excluded: frozenset[OptionalLibrary] = frozenset(), natives: Natives = IN_PROCESS
) -> Callable[[bytes, int], bytes]:
    """The LZO1X block decoder raw LZO1X and lzop pick (``lzop_codec``), with
    compress-utils left out: archivey-speedups' kernel when ``call.speedup`` gives it
    under ``excluded`` and ``natives``' isolation, else the Python decoder."""
    isolation = "NATIVE_DECODERS" if natives.isolated else "KNOWN_CRASHES"
    call = CodecCall(_speedups=CallSpeedups(excluded, isolation=isolation))
    return lzop_codec._kernel(call) or lzo1x_decompress_python


# ``ab`` and one long match of distance 2: 1000 bytes from a few.
_LZO_BLOCK = bytes([19]) + b"ab" + b"\x20" + bytes(3) + bytes([200, 4, 0]) + b"\x11\0\0"


@requires("archivey_compressors")
def test_lzo_uses_the_kernel_unless_switched_off_or_no_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        deps,
        "compress_utils",
        deps.LazyOptional(OptionalLibrary.COMPRESS_UTILS, present=False),
    )
    module = _fake(monkeypatch, lzo1x=1)
    _child_kernels(monkeypatch, None)
    for excluded, natives, used in (
        (frozenset(), IN_PROCESS, True),
        (EXCLUDED, IN_PROCESS, False),
        (frozenset(), ISOLATED, False),
    ):
        _FakeLzo1x.calls = []
        decode = lzo1x_decompressor(excluded, natives)
        assert decode(_LZO_BLOCK, 1000) == lzo1x_decompress_python(_LZO_BLOCK, 1000)
        assert bool(_FakeLzo1x.calls) is used
        assert (decode is lzo1x_decompress_python) is not used
    # The decoder child's kernel (here the fake stands in for it).
    _child_kernels(monkeypatch, module)
    _FakeLzo1x.calls = []
    decode = lzo1x_decompressor(frozenset(), ISOLATED)
    assert decode(_LZO_BLOCK, 1000) == lzo1x_decompress_python(_LZO_BLOCK, 1000)
    assert _FakeLzo1x.calls
    _fake(monkeypatch, lzo1x=0)
    assert lzo1x_decompressor(frozenset(), IN_PROCESS) is lzo1x_decompress_python


@requires("archivey_compressors")
def test_an_lzo_block_shorter_than_its_limit_is_decoded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SquashFS block gives only the most it can decode to: the kernel takes it as
    ``max_size`` and decodes the block once."""
    _fake(monkeypatch, lzo1x=1)
    decode = lzo1x_decompressor(frozenset(), IN_PROCESS)
    assert decode(_LZO_BLOCK, 4096) == lzo1x_decompress_python(_LZO_BLOCK, 4096)
    assert _FakeLzo1x.calls == [4096]
    with pytest.raises(LzoError, match="decodes to more than 999 bytes"):
        decode(_LZO_BLOCK, 999)


@requires("archivey_compressors")
def test_an_lzop_read_lists_the_kernel_it_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A codec's ``call.speedup`` kernel is listed in ``backends_used``, as core's
    own kernels are."""
    _fake(monkeypatch, lzo1x=1)
    with open_archive(LZOP_TEXT) as reader:
        assert reader.read(next(iter(reader)).name) == LZOP_DATA
        assert ("library", "archivey_speedups", "lzop") in [
            (use.kind, use.name, use.used_for) for use in reader.backends_used
        ]


@requires("archivey_compressors")
def test_a_panic_in_an_lzo_read_is_corruption(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, lzo1x=1)
    _FakeLzo1x.panic = True
    decode = lzo1x_decompressor(frozenset(), IN_PROCESS)
    with pytest.raises(CorruptionError, match="LZO1X decoder failed") as info:
        decode(_LZO_BLOCK, 1000)
    assert isinstance(info.value.__cause__, PanicException)
    with (
        pytest.raises(CorruptionError, match="LZO1X decoder failed"),
        open_stream(LZOP_TEXT) as stream,
    ):
        stream.read()
    _FakeLzo1x.calls = []
    with open_stream(LZOP_TEXT, config=OFF) as stream:
        assert stream.read() == LZOP_DATA
    assert _FakeLzo1x.calls == []


@pytest.mark.parametrize("sizes", [{}, {"out_size": 3, "max_size": 3}])
def test_lzo_takes_exactly_one_size(
    monkeypatch: pytest.MonkeyPatch, sizes: dict[str, int]
) -> None:
    """A call with both sizes or neither is refused before decoding."""
    decompress = rust.lzo1x_decompress(_fake(monkeypatch, lzo1x=1))
    with pytest.raises(TypeError, match="exactly one of out_size= and max_size="):
        decompress(_LZO_BLOCK, **sizes)
    assert _FakeLzo1x.calls == []


def test_a_zipcrypto_state_refuses_every_call_after_a_panic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a panic the kernel's state may be half updated: the wrapper raises the
    same error again and never calls the kernel object."""
    _fake(monkeypatch, zipcrypto=1)
    keys = zipcrypto.new_keys(b"pw")
    _FakeDecryptor.panic = True
    with pytest.raises(CorruptionError, match="ZipCrypto decoder failed") as info:
        keys.decrypt(b"x" * 100)
    calls = _FakeDecryptor.calls
    for again in (lambda: keys.decrypt(b"x" * 100), keys.copy):
        with pytest.raises(CorruptionError) as repeat:
            again()
        _assert_raised_again(repeat.value, info.value)
    assert _FakeDecryptor.calls == calls
    # Errors other than a panic leave the state usable.
    _FakeDecryptor.panic = False
    other = zipcrypto.new_keys(b"pw")
    with pytest.raises(TypeError):
        other.decrypt(None)  # type: ignore[arg-type]
    assert other.decrypt(b"abc") == zipcrypto_twin.Decryptor(b"pw").decrypt(b"abc")


def test_a_panic_on_the_zipcrypto_header_closes_the_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from archivey.internal.backends.zip.reader import ZipReader

    _fake(monkeypatch, zipcrypto=1)
    _FakeDecryptor.panic_header = True
    opened: list[io.IOBase] = []
    original = ZipReader._open_raw_payload

    def track(self: ZipReader, loc: object, member: object) -> object:
        raw = original(self, loc, member)  # type: ignore[arg-type]
        opened.append(raw)  # type: ignore[arg-type]
        return raw

    monkeypatch.setattr(ZipReader, "_open_raw_payload", track)
    raw = build_zipcrypto_zip(b"pw", b"a.txt", b"x" * 5000)
    with (
        pytest.raises(CorruptionError, match="ZipCrypto decoder failed"),
        open_archive(io.BytesIO(raw), password=b"pw") as reader,
    ):
        reader.read("a.txt")
    assert opened
    assert all(stream.closed for stream in opened)


def test_only_a_panic_cause_keeps_corruption_from_the_password_check() -> None:
    plain = CorruptionError("bad")
    assert not kernels.caused_by_panic(plain)
    try:
        try:
            raise PanicException("boom")
        except PanicException as panic:
            raise CorruptionError("wrapped") from panic
    except CorruptionError as exc:
        assert kernels.caused_by_panic(exc)
        try:
            raise CorruptionError("outer") from exc
        except CorruptionError as outer:
            assert kernels.caused_by_panic(outer)


def test_other_exceptions_pass_unchanged() -> None:
    with pytest.raises(KeyboardInterrupt), _select.panic_to_corruption("x"):
        raise KeyboardInterrupt


# ── ADC, LZFSE and LZVN ───────────────────────────────────────────────────────────────


def _fake_apple(
    monkeypatch: pytest.MonkeyPatch,
    panic: bool = False,
    child: bool = False,
    **kernels: int,
):
    """A fake package whose ``adc``, ``lzfse`` and ``lzvn`` run the Python decoders with
    the kernel's ``max_size`` contract, recording each call as ``(kernel, max_size)``;
    with ``panic`` set, each raises the fake panic instead. Under ``NATIVE_DECODERS``
    the fake also stands in for the decoder child's package when ``child`` is set;
    otherwise no child can run the package."""
    module = _fake(monkeypatch, **kernels)
    _child_kernels(monkeypatch, module if child else None)
    calls: list[tuple[str, int]] = []

    def kernel(name: str, python):
        def decompress(data: bytes, *, max_size: int) -> bytes:
            calls.append((name, max_size))
            if panic:
                raise PanicException("index out of bounds")
            try:
                return python(data, max_size)
            except TruncatedError as exc:
                raise module.TruncatedDataError(exc.raw_message) from None
            except CorruptionError as exc:
                raise module.CorruptDataError(exc.raw_message) from None

        return types.SimpleNamespace(decompress=decompress)

    module.adc = kernel("adc", adc_decompress)
    module.lzfse = kernel("lzfse", lzfse_decompress)
    module.lzvn = kernel("lzvn", lzvn_decompress)
    return calls


def _read_all(path: Path, config: ArchiveyConfig | None = None) -> dict[str, bytes]:
    with open_archive(path, config=config) as reader:
        return {m.name: reader.read(m) for m in reader.members() if m.is_file}


def decoder(
    name: Literal["adc", "lzfse", "lzvn"],
    excluded: frozenset[OptionalLibrary],
    *,
    isolated: bool,
) -> Callable[[bytes, int], bytes]:
    """DMG's ADC, LZFSE or LZVN decoder (``udif.apple_decoder``) for a reader whose
    policy turns ``excluded`` off, under ``NATIVE_DECODERS`` when ``isolated``."""
    from archivey_dmg import udif

    from archivey.formats import ReaderContext

    config = ArchiveyConfig(
        formats=FormatPolicy(exclude_libraries=excluded),
        **({"process_isolation": ProcessIsolation.NATIVE_DECODERS} if isolated else {}),
    )

    def unused(*args: object) -> object:
        raise AssertionError("not used")

    context = ReaderContext(
        encoding=None,
        archive_name=None,
        config=config,
        decompress=unused,
        report=unused,
        link_target_unavailable=unused,
        hold=unused,
        charge_metadata=unused,
    )
    return udif.apple_decoder(context, name)


@requires("archivey_dmg")
def test_lzfse_uses_the_kernel_unless_switched_off_or_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_apple(monkeypatch, lzfse=1, lzvn=1)
    lzfse = decoder("lzfse", frozenset(), isolated=False)
    lzvn = decoder("lzvn", frozenset(), isolated=False)
    stream = b"bvx-\x03\0\0\0abc" + b"bvx$"
    assert lzfse(stream, 3) == b"abc"
    assert lzvn(bytes([0x40, 0x01]) + b"a" + bytes([0x06]) + bytes(7), 4) == b"aaaa"
    assert calls == [("lzfse", 3), ("lzvn", 4)]
    # The kernel's errors come back as the Python decoder's, with its message.
    with pytest.raises(CorruptionError, match="decodes to more than 2 bytes"):
        lzfse(stream, 2)
    with pytest.raises(TruncatedError, match="ends before its end-of-stream block"):
        lzfse(stream[:-1], 3)
    # Switched off, or isolated with no decoder child that can run the package.
    for excluded, isolated in ((EXCLUDED, False), (frozenset(), True)):
        assert decoder("lzfse", excluded, isolated=isolated) is lzfse_decompress
        assert decoder("lzvn", excluded, isolated=isolated) is lzvn_decompress
    # Isolated with a decoder child: the child's kernels.
    calls = _fake_apple(monkeypatch, child=True, lzfse=1, lzvn=1)
    assert decoder("lzfse", frozenset(), isolated=True)(stream, 3) == b"abc"
    assert decoder("lzvn", frozenset(), isolated=True)(b"\x06" + bytes(7), 0) == b""
    assert calls == [("lzfse", 3), ("lzvn", 0)]
    _fake_apple(monkeypatch, lzfse=0, lzvn=1)
    assert decoder("lzfse", frozenset(), isolated=False) is lzfse_decompress


@requires("archivey_dmg")
def test_adc_uses_the_kernel_unless_switched_off_or_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_apple(monkeypatch, adc=1)
    adc = decoder("adc", frozenset(), isolated=False)
    run = bytes([0x80]) + b"a" + bytes([0x00, 0x00])
    assert adc(run, 4) == b"aaaa"
    assert calls == [("adc", 4)]
    # The kernel's errors come back as the Python decoder's, with its message.
    with pytest.raises(CorruptionError, match="decodes to more than 3 bytes"):
        adc(run, 3)
    with pytest.raises(TruncatedError, match="ends inside a match"):
        adc(run[:-1], 4)
    for excluded, isolated in ((EXCLUDED, False), (frozenset(), True)):
        assert decoder("adc", excluded, isolated=isolated) is adc_decompress
    calls = _fake_apple(monkeypatch, child=True, adc=1)
    assert decoder("adc", frozenset(), isolated=True)(run, 4) == b"aaaa"
    assert calls == [("adc", 4)]
    _fake_apple(monkeypatch, adc=0)
    assert decoder("adc", frozenset(), isolated=False) is adc_decompress


@requires("archivey_dmg")
def test_an_adc_image_reads_through_the_kernel_unless_switched_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A UDCO image's ADC runs go through the ADC kernel, in the decoder child under
    ``NATIVE_DECODERS``; switched off, the Python decoder reads the same bytes."""
    path = DMG_FIXTURES / "hfs-UDCO.dmg"
    expected = _read_all(path, OFF)
    calls = _fake_apple(monkeypatch, adc=1)
    assert _read_all(path) == expected
    assert {name for name, _size in calls} == {"adc"}
    calls = _fake_apple(monkeypatch, child=True, adc=1)
    isolated = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    assert _read_all(path, isolated) == expected
    assert {name for name, _size in calls} == {"adc"}


@requires("archivey_dmg")
def test_dmg_and_hfs_reads_use_the_kernels_unless_switched_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ULFO image's runs go through the LZFSE kernel, and its decmpfs file
    ``compressed.txt`` (type 8) through the LZVN one, in the decoder child under
    ``NATIVE_DECODERS``; with the switch off, or under ``NATIVE_DECODERS`` with no
    child that can run the package, the Python decoders read the same bytes."""
    path = DMG_FIXTURES / "hfs-ULFO.dmg"
    expected = _read_all(path, OFF)
    calls = _fake_apple(monkeypatch, lzfse=1, lzvn=1)
    assert _read_all(path) == expected
    assert {name for name, _size in calls} == {"lzfse", "lzvn"}
    calls.clear()
    isolated = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    for config in (OFF, isolated):
        assert _read_all(path, config) == expected
    assert calls == []
    calls = _fake_apple(monkeypatch, child=True, lzfse=1, lzvn=1)
    assert _read_all(path, isolated) == expected
    assert {name for name, _size in calls} == {"lzfse", "lzvn"}


@requires("archivey_dmg")
@pytest.mark.parametrize(
    ("name", "kernel", "match"),
    [
        ("hfs-ULFO.dmg", "lzfse", "lzfse run .* LZFSE decoder failed"),
        ("hfs-UDCO.dmg", "adc", "adc run .* ADC decoder failed"),
        # compressed.txt is decmpfs type 8: LZVN chunks in its resource fork.
        ("hfs-UDRO.dmg", "lzvn", "compressed data of file .* LZVN decoder failed"),
    ],
)
def test_a_panic_in_a_dmg_read_is_corruption_caused_by_it(
    monkeypatch: pytest.MonkeyPatch, name: str, kernel: str, match: str
) -> None:
    """A panic in either kernel reaches the caller as ``CorruptionError`` that names
    the run or the file, with the panic as its cause."""
    _fake_apple(monkeypatch, panic=True, **{kernel: 1})
    with pytest.raises(CorruptionError, match=match) as info:
        _read_all(DMG_FIXTURES / name)
    assert kernels.caused_by_panic(info.value)
    assert isinstance(info.value.__cause__, PanicException)


@requires("archivey_dmg")
def test_opening_a_dmg_without_lzfse_runs_looks_up_no_kernel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The LZFSE decoder is chosen at the first LZFSE run: opening and listing an
    image with none (UDRO) never looks up the LZFSE or LZVN kernel."""
    looked_up: list[str] = []
    lookup = kernels.decoding_kernels

    def spy(name: str, excluded: frozenset[OptionalLibrary], *, isolated: bool):
        looked_up.append(name)
        return lookup(name, excluded, isolated=isolated)

    monkeypatch.setattr(kernels, "decoding_kernels", spy)
    with open_archive(DMG_FIXTURES / "hfs-UDRO.dmg") as reader:
        assert reader.members()
    assert not {"lzfse", "lzvn"} & set(looked_up)
    _read_all(DMG_FIXTURES / "hfs-ULFO.dmg")
    assert "lzfse" in looked_up


# ── LZH ───────────────────────────────────────────────────────────────────────────────

LHASA = Path(__file__).parent / "fixtures" / "external" / "lha_lhasa"
ARJ_FIXTURES = Path(__file__).parent / "fixtures" / "external" / "arj_310"
ZOO_FIXTURES = Path(__file__).parent / "fixtures" / "external" / "zoo_210"


def _fake_lzh(
    monkeypatch: pytest.MonkeyPatch, *, panic: bool = False, **kernels: int
) -> list[str]:
    """A fake package whose ``lzh.Decompressor`` is the Python decoder raising the
    package's errors, recording each method it is built for; with ``panic`` set, its
    ``decompress`` raises the fake panic."""
    module = _fake(monkeypatch, **kernels)
    _child_kernels(monkeypatch, None)
    built: list[str] = []

    class Decompressor:
        def __init__(self, method: str, size: int) -> None:
            built.append(method)
            self._d = lzh_decompressor(method, size)

        def _run(self, call):
            if panic:
                raise PanicException("index out of bounds")
            try:
                return call()
            except TruncatedError as exc:
                raise module.TruncatedDataError(exc.raw_message) from None
            except CorruptionError as exc:
                raise module.CorruptDataError(exc.raw_message) from None

        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            return self._run(lambda: self._d.decompress(data, max_length))

        def flush(self, max_length: int = -1) -> bytes:
            return self._run(lambda: self._d.flush(max_length))

        @property
        def eof(self) -> bool:
            return self._d.eof

        @property
        def needs_input(self) -> bool:
            return self._d.needs_input

        @property
        def ends_clean(self) -> bool:
            return self._d.ends_clean

    module.lzh = types.SimpleNamespace(Decompressor=Decompressor)
    return built


@requires("archivey_legacy_formats")
def test_lha_arj_and_zoo_read_through_the_lzh_kernel_unless_switched_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LHA's -lh1-, -lh5- and -lh7- members, ARJ's method 1 to 4 members and Zoo's LZW
    and LZH members decode through the LZH kernel; switched off, isolated with no
    decoder child, or with a kernel older than revision 3 (no ``ends_clean`` or Zoo
    LZW), the Python decoder reads the same bytes."""
    paths = [
        LHASA / "lha_os2_208_h3_lh5.lzh",
        LHASA / "lha_unix114i_h2_lh7.lzh",
        LHASA / "lharc113_lh1.lzh",
        ARJ_FIXTURES / "method1.arj",
        ARJ_FIXTURES / "method4.arj",
        ZOO_FIXTURES / "methods.zoo",
    ]
    expected = {path: _read_all(path, OFF) for path in paths}
    built = _fake_lzh(monkeypatch, lzh=3)
    for path in paths:
        assert _read_all(path) == expected[path], path
    assert set(built) == {"-lh1-", "-lh5-", "-lh7-", "arj", "arj4", "zoo_lzw"}
    built.clear()
    isolated = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    for path in paths:
        assert _read_all(path, isolated) == expected[path], path
        assert _read_all(path, OFF) == expected[path], path
    assert built == []
    for revision in (0, 1, 2):
        built = _fake_lzh(monkeypatch, lzh=revision)
        assert _read_all(paths[2]) == expected[paths[2]]
        assert built == []


@requires("archivey_legacy_formats")
@pytest.mark.parametrize(
    "path",
    [
        LHASA / "lha_os2_208_h3_lh5.lzh",
        LHASA / "lharc113_lh1.lzh",
        ARJ_FIXTURES / "method1.arj",
        ARJ_FIXTURES / "method4.arj",
        ZOO_FIXTURES / "methods.zoo",
    ],
)
def test_a_panic_in_the_lzh_kernel_is_corruption_caused_by_it(
    monkeypatch: pytest.MonkeyPatch, path: Path
) -> None:
    _fake_lzh(monkeypatch, panic=True, lzh=3)
    with pytest.raises(CorruptionError) as info:
        _read_all(path)
    assert kernels.caused_by_panic(info.value)


def _legacy_zip_bytes() -> bytes:
    """A ZIP with a member of each legacy method: Shrink, Reduce 1 and 4, Implode
    with both settings, by PKZIP 1.01 and with a zero coded after the data, and DCL
    Implode."""
    from tests.zip_legacy_build import (
        build_zip,
        dcl_implode_entry,
        implode_entry,
        reduce_entry,
        shrink_entry,
    )

    data = b"".join(b"line %d of the legacy methods\n" % i for i in range(400))
    return build_zip(
        [
            shrink_entry("shrunk.txt", data),
            reduce_entry("reduced1.txt", data, factor=1),
            reduce_entry("reduced4.txt", data, factor=4),
            implode_entry("imploded.txt", data, large_window=False, literal_tree=False),
            implode_entry("imploded8k.txt", data, large_window=True, literal_tree=True),
            implode_entry(
                "pkzip101.txt", data, large_window=True, literal_tree=False, early=True
            ),
            implode_entry(
                "extra-zero.txt", data, large_window=True, literal_tree=True, after=[0]
            ),
            dcl_implode_entry("dcl.txt", data, coded=True, window_bits=5),
        ]
    )


def _read_bytes(raw: bytes, config: ArchiveyConfig | None = None) -> dict[str, bytes]:
    with open_archive(io.BytesIO(raw), config=config) as reader:
        return {m.name: reader.read(m) for m in reader.members() if m.is_file}


def _fake_zip_legacy(
    monkeypatch: pytest.MonkeyPatch, *, panic: bool = False, **kernels: int
) -> list[int]:
    """A fake package whose ``zip_legacy.Decompressor`` is the Python decoder raising
    the package's errors, recording each method it is built for; with ``panic`` set,
    its ``decompress`` raises the fake panic."""
    module = _fake(monkeypatch, **kernels)
    _child_kernels(monkeypatch, None)
    built: list[int] = []

    class Decompressor:
        def __init__(self, method: int, size: int | None, flags: int = 0) -> None:
            built.append(method)
            self._d = zip_legacy_decompressor(method, size, flags)

        def _run(self, call):
            if panic:
                raise PanicException("index out of bounds")
            try:
                return call()
            except TruncatedError as exc:
                raise module.TruncatedDataError(exc.raw_message) from None
            except CorruptionError as exc:
                raise module.CorruptDataError(exc.raw_message) from None

        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            return self._run(lambda: self._d.decompress(data, max_length))

        def end_input(self) -> None:
            self._run(self._d.end_input)

        @property
        def eof(self) -> bool:
            return self._d.eof

        @property
        def unused_data(self) -> bytes:
            return self._d.unused_data

        @property
        def needs_input(self) -> bool:
            return self._d.needs_input

    module.zip_legacy = types.SimpleNamespace(Decompressor=Decompressor)
    return built


@requires("archivey_legacy_formats")
def test_legacy_zip_methods_read_through_the_kernel_unless_switched_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shrink, Reduce, Implode and DCL Implode members decode through the zip_legacy
    kernel; switched off, or isolated with no decoder child, the Python decoder reads
    the same bytes."""
    raw = _legacy_zip_bytes()
    expected = _read_bytes(raw, OFF)
    built = _fake_zip_legacy(monkeypatch, zip_legacy=2)
    assert _read_bytes(raw) == expected
    assert sorted(set(built)) == [1, 2, 5, 6, 10]
    built.clear()
    isolated = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    assert _read_bytes(raw, isolated) == expected
    assert _read_bytes(raw, OFF) == expected
    assert built == []
    built = _fake_zip_legacy(monkeypatch, zip_legacy=0)
    assert _read_bytes(raw) == expected
    assert built == []


@requires("archivey_legacy_formats")
def test_a_panic_in_the_zip_legacy_kernel_is_corruption_caused_by_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_zip_legacy(monkeypatch, panic=True, zip_legacy=2)
    with pytest.raises(CorruptionError) as info:
        _read_bytes(_legacy_zip_bytes())
    assert kernels.caused_by_panic(info.value)


def _ppmd_zip(stored: bytes, data: bytes) -> bytes:
    """A ZIP of one PPMd member: order 6, a 1 MiB model, restore method 0."""
    header = struct.pack("<H", 5)
    return build_minimal_zip(b"p.txt", header + stored, data, 98)


_PPMD_DATA = b"archivey reads PPMd: " * 6 + bytes(range(40))
# ``_PPMD_DATA`` as pyppmd writes it, order 6: PPMd7, and PPMd8 with its
# end mark. The data fits any model, so its size does not change them.
_PPMD7_1M = base64.b85decode(
    "0AUjhK1v+b)8z9)vhtM~MT9iHT1(rv4KSkge>$lv-d+R_`LL&%TMYgq9<-XXb|+0x6{XkiVhBM(=Ao0a"
    "-iK^hv}7*;"
)
_PPMD8 = base64.b85decode(
    "VG|4v^=D*fRU$6z%rH2Ug%qAOc=-YdC-ku}dcSB$v%Rz{8A%-c+5(OEKtz9ZJn%acSN&bq-i>&+5kLsw)"
    "{EnkAwJvy"
)


def _fake_ppmd(
    monkeypatch: pytest.MonkeyPatch,
    raises: BaseException | None = None,
    revision: int = 1,
) -> list[tuple]:
    """A fake package whose ``ppmd.Decompressor`` returns ``_PPMD_DATA`` for any input,
    or raises ``raises``; returns the arguments of each one built."""
    module = _fake(monkeypatch, ppmd=revision)
    _child_kernels(monkeypatch, None)
    built: list[tuple] = []

    class Decompressor:
        eof = False
        unused_data = b""

        def __init__(self, *args: object, **kwargs: object) -> None:
            built.append((*args, kwargs))

        @property
        def needs_input(self) -> bool:
            return not self.eof

        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            if raises is not None:
                raise raises
            self.eof = True
            return _PPMD_DATA

        def end_input(self) -> None:
            pass

    module.ppmd = types.SimpleNamespace(Decompressor=Decompressor)
    return built


def _absent_pyppmd(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "pyppmd", deps.LazyOptional("pyppmd", present=False))


def test_ppmd_reads_through_the_kernel_without_pyppmd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With archivey-speedups, a PPMd member needs neither pyppmd nor a child process,
    and ``backends_used`` names the package that decoded it."""
    raw = _ppmd_zip(_PPMD8, _PPMD_DATA)
    built = _fake_ppmd(monkeypatch)
    _absent_pyppmd(monkeypatch)
    with open_archive(io.BytesIO(raw)) as reader:
        assert reader.read("p.txt") == _PPMD_DATA
        libraries = [u.name for u in reader.backends_used if u.kind == "library"]
    assert libraries == ["archivey_speedups"]
    assert built == [
        (8, 6, 1 << 20, {"restore_method": 0, "size": len(_PPMD_DATA)}),
    ]


@pytest.mark.parametrize("case", ["switched off", "an old kernel"])
@pytest.mark.parametrize("isolated", [False, True])
def test_ppmd_needs_pyppmd_where_the_kernel_cannot_run(
    case: str, isolated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _ppmd_zip(_PPMD8, _PPMD_DATA)
    built = _fake_ppmd(monkeypatch, revision=0 if case == "an old kernel" else 1)
    _child_kernels(monkeypatch, None)
    _absent_pyppmd(monkeypatch)
    config = OFF if case == "switched off" else ArchiveyConfig()
    if isolated:
        config = dataclasses.replace(
            config, process_isolation=ProcessIsolation.NATIVE_DECODERS
        )
    with pytest.raises(PackageNotInstalledError, match="pyppmd"):
        _read_bytes(raw, config)
    assert built == []


@pytest.mark.parametrize(
    "pyppmd_there", [False, pytest.param(True, marks=requires("pyppmd"))]
)
def test_ppmd_with_no_child_for_the_kernel_is_a_shortage(
    pyppmd_there: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a missing package, and no advice to run pyppmd in this process: the kernel
    decodes here under ``KNOWN_CRASHES``."""
    from archivey.internal.streams.codecs import ppmd_codec, ppmd_decoder

    built = _fake_ppmd(monkeypatch)
    _child_kernels(monkeypatch, None)
    if not pyppmd_there:
        _absent_pyppmd(monkeypatch)
    for module in (ppmd_codec, ppmd_decoder):
        monkeypatch.setattr(module, "ppmd_child_unavailable_reason", lambda: "no child")
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    with pytest.raises(
        ResourceUnavailableError,
        match="process_isolation=NATIVE_DECODERS.*KNOWN_CRASHES",
    ):
        _read_bytes(_ppmd_zip(_PPMD8, _PPMD_DATA), config)
    assert built == []


@requires("pyppmd")
def test_ppmd_falls_back_to_a_pyppmd_child_when_the_kernel_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _fake_ppmd(monkeypatch)
    _child_kernels(monkeypatch, None)
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    read = _read_bytes(_ppmd_zip(_PPMD8, _PPMD_DATA), config)
    assert list(read.values()) == [_PPMD_DATA]
    assert built == []


def test_ppmd_model_memory_is_checked_before_the_kernel_allocates_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _fake_ppmd(monkeypatch)
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=1 << 19))
    with pytest.raises(ResourceLimitError, match="PPMd8 memory size"):
        _read_bytes(_ppmd_zip(_PPMD8, _PPMD_DATA), config)
    assert built == []


def test_a_panic_in_the_ppmd_kernel_is_corruption_caused_by_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ppmd(monkeypatch, PanicException("index out of bounds"))
    with pytest.raises(CorruptionError) as info:
        _read_bytes(_ppmd_zip(_PPMD8, _PPMD_DATA))
    assert kernels.caused_by_panic(info.value)


def test_a_model_the_ppmd_kernel_cannot_allocate_is_a_shortage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ppmd(monkeypatch, MemoryError("cannot allocate the model"))
    with pytest.raises(ResourceUnavailableError, match="mem_size=1048576") as info:
        _read_bytes(_ppmd_zip(_PPMD8, _PPMD_DATA))
    assert not isinstance(info.value, CorruptionError)


_BROTLI_DATA = b"archivey reads Brotli: " * 6
# ``_BROTLI_DATA`` as brotli 1.2 writes it.
_BROTLI = base64.b85decode("8;Jn$#cga|&vv$6P$LKe>r{m#SSFCz_E35(OmkfX")


def _fake_brotli(
    monkeypatch: pytest.MonkeyPatch,
    raises: BaseException | None = None,
    revision: int = 1,
) -> list[object]:
    """A fake package whose ``brotli.Decompressor`` takes ``_BROTLI`` and gives its data
    and the bytes after it, or raises ``raises``; returns each one built."""
    module = _fake(monkeypatch, brotli=revision)
    _child_kernels(monkeypatch, None)
    built: list[object] = []

    class Decompressor:
        eof = False
        unused_data = b""
        _given = b""

        def __init__(self) -> None:
            built.append(self)

        @property
        def needs_input(self) -> bool:
            return not self.eof

        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            if raises is not None:
                raise raises
            self._given += data
            if self.eof or len(self._given) < len(_BROTLI):
                return b""
            self.eof = True
            self.unused_data = self._given[len(_BROTLI) :]
            return _BROTLI_DATA

    module.brotli = types.SimpleNamespace(Decompressor=Decompressor)
    return built


def _absent_brotli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "brotli", deps.LazyOptional("brotli", present=False))


def _read_brotli(
    data: bytes, config: ArchiveyConfig | None = None, *, pipe: bool = False
) -> tuple[bytes, list[str], int]:
    """The data of a ``.br``, the libraries that decoded it, and the count of the bytes
    after its end (0: none reported)."""
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
    with open_archive_or_pipe(source, format="br", config=config, pipe=pipe) as reader:
        parts = [s.read() for _, s in reader.stream_members() if s is not None]
        libraries = [u.name for u in reader.backends_used if u.kind == "library"]
        after = reader.diagnostics.counts.get(DiagnosticCode.ARCHIVE_TRAILING_DATA, 0)
    return b"".join(parts), libraries, after


@requires("archivey_compressors")
@pytest.mark.parametrize("pipe", [False, True])
def test_brotli_reads_through_the_kernel_without_its_package(
    pipe: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel says where the stream ends, so the bytes after it are reported from a
    pipe too, and ``backends_used`` names the package that decoded the file."""
    built = _fake_brotli(monkeypatch)
    _absent_brotli(monkeypatch)
    speedups = ["archivey_speedups"]
    assert _read_brotli(_BROTLI, pipe=pipe) == (_BROTLI_DATA, speedups, 0)
    assert _read_brotli(_BROTLI + b"after", pipe=pipe) == (_BROTLI_DATA, speedups, 1)
    assert built
    availability = format_availability("br")
    assert availability.support is FormatSupport.FULL


@requires("archivey_compressors")
@pytest.mark.parametrize("case", ["switched off", "an old kernel"])
def test_brotli_needs_its_package_where_the_kernel_cannot_run(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = _fake_brotli(monkeypatch, revision=0 if case == "an old kernel" else 1)
    _absent_brotli(monkeypatch)
    with pytest.raises(PackageNotInstalledError, match="brotli"):
        _read_brotli(_BROTLI, OFF if case == "switched off" else None)
    assert built == []


@requires("archivey_compressors")
def test_brotli_with_no_child_for_the_kernel_is_a_shortage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not a missing package: brotli would need a child too."""
    built = _fake_brotli(monkeypatch)
    _absent_brotli(monkeypatch)
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    with pytest.raises(ResourceUnavailableError, match="process_isolation"):
        _read_brotli(_BROTLI, config)
    assert built == []


@requires("brotli")
def test_the_brotli_package_is_listed_when_it_decodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _fake_brotli(monkeypatch)
    assert _read_brotli(_BROTLI, OFF) == (_BROTLI_DATA, ["brotli"], 0)
    assert built == []


@requires("archivey_compressors")
def test_brotli_kernel_faults(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_brotli(monkeypatch, PanicException("index out of bounds"))
    with pytest.raises(CorruptionError) as info:
        _read_brotli(_BROTLI)
    assert kernels.caused_by_panic(info.value)
    _fake_brotli(monkeypatch, MemoryError("cannot allocate the window"))
    with pytest.raises(ResourceUnavailableError, match="could not allocate its window"):
        _read_brotli(_BROTLI)


@requires("pyppmd")
@pytest.mark.parametrize("stored", [_PPMD7_1M, _PPMD8], ids=["ppmd7", "ppmd8"])
def test_a_model_pyppmd_cannot_allocate_in_this_process_is_a_shortage(
    stored: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under ``ProcessIsolation.NONE``, as in its child and with the kernel."""
    import pyppmd

    def refuse(*args: object) -> None:
        raise MemoryError

    monkeypatch.setattr(pyppmd, "Ppmd7Decoder", refuse)
    monkeypatch.setattr(pyppmd, "Ppmd8Decoder", refuse)
    variant = 7 if stored is _PPMD7_1M else 8
    got, error, message = _ppmd_outcome(variant, stored, len(_PPMD_DATA), _PPMD_LIBRARY)
    assert (got, error) == (b"", ResourceUnavailableError)
    assert "mem_size=1048576" in message


# ── The real package ──────────────────────────────────────────────────────────────────


def _lzw_kernel() -> LzwFactory:
    """archivey-speedups' ``lzw.Decompressor``, which the test needs to run."""
    make = kernels.lzw(frozenset(), isolated=False)
    assert make is not None
    return make


needs_speedups = pytest.mark.skipif(
    not deps.archivey_speedups.available(), reason="archivey-speedups is not installed"
)


@needs_speedups
def test_lha_uses_the_kernel_and_reads_the_same() -> None:
    assert kernels.crc16_arc(frozenset()) is not None
    data = bytes(range(256)) * 400
    raw = archive([Member(b"a.bin", data), Member(b"b.txt", b"text\n" * 100)])
    results = []
    for config in (None, OFF):
        with open_archive(
            io.BytesIO(raw), format=ArchiveFormat("lha"), config=config
        ) as reader:
            results.append({m.name: reader.read(m) for m in reader.members()})
    assert results[0] == results[1]
    assert results[0]["a.bin"] == data
    bad = bytearray(raw)
    bad[-50] ^= 1  # inside the last member's data: its CRC-16 fails
    errors = []
    for config in (None, OFF):
        with open_archive(
            io.BytesIO(bytes(bad)), format=ArchiveFormat("lha"), config=config
        ) as reader:
            try:
                for m in reader.members():
                    reader.read(m)
            except CorruptionError as exc:
                errors.append(str(exc))
    assert len(errors) == 2
    assert errors[0] == errors[1]


@needs_speedups
@pytest.mark.parametrize(
    "compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED], ids=["stored", "deflate"]
)
def test_zipcrypto_uses_the_kernel_and_reads_the_same(compression: int) -> None:
    keys = zipcrypto.new_keys(b"pw")
    assert isinstance(keys, rust.ZipCryptoDecryptor)
    assert isinstance(zipcrypto.new_keys(b"pw", EXCLUDED), zipcrypto_twin.Decryptor)
    data = b"secret data " * 5000
    raw = build_zipcrypto_zip(b"pw", b"a.txt", data, compression=compression)
    for config in (None, OFF):
        with open_archive(io.BytesIO(raw), password=b"pw", config=config) as reader:
            assert reader.read("a.txt") == data


@needs_speedups
def test_zipcrypto_candidate_passwords_pick_the_same_one() -> None:
    raw = build_stored_zipcrypto_zip([(b"right", b"a.txt", b"payload " * 1000)])
    for config in (None, OFF):
        with open_archive(
            io.BytesIO(raw), password=[b"wrong1", b"right", b"wrong2"], config=config
        ) as reader:
            assert reader.read("a.txt") == b"payload " * 1000


@needs_speedups
def test_zipcrypto_kernel_matches_python_keys() -> None:
    header = bytes(range(12))
    body = bytes(range(256)) * 300
    native_keys, native_check = zipcrypto.keys_after_header(b"pw", header)
    python_keys, python_check = zipcrypto.keys_after_header(b"pw", header, EXCLUDED)
    assert native_check == python_check
    copy = native_keys.copy()
    assert native_keys.decrypt(body) == python_keys.decrypt(body)
    assert copy.decrypt(body[:10]) == zipcrypto.keys_after_header(
        b"pw", header, EXCLUDED
    )[0].decrypt(body[:10])
    assert zipcrypto.parallel_plaintext_crc32(
        [b"a", b"pw"], header, io.BytesIO(body)
    ) == zipcrypto.parallel_plaintext_crc32(
        [b"a", b"pw"], header, io.BytesIO(body), excluded=EXCLUDED
    )


@needs_speedups
@pytest.mark.parametrize(
    "name", ["riscv_lzma2.7z", "riscv_offset_lzma2.7z", "riscv_special_lzma2.7z"]
)
def test_7z_riscv_uses_the_kernel_and_reads_the_same(name: str) -> None:
    make = branch_maker(FILTER_RISCV, 0, excluded=frozenset(), natives=IN_PROCESS)
    assert make is not None
    assert isinstance(make(), rust.BranchDecoder)
    results = []
    for config in (None, OFF):
        with open_archive(RISCV_7Z.with_name(name), config=config) as reader:
            results.append([reader.read(m) for m in reader.members()])
    assert results[0] == results[1]


def _read_z(raw: bytes, config: ArchiveyConfig | None, piece: int) -> tuple:
    """All of ``raw`` read in ``piece``-byte reads, then the error, if any."""
    out = bytearray()
    with open_stream(
        io.BytesIO(raw), format=StreamFormat("Z"), config=config
    ) as stream:
        try:
            while chunk := stream.read(piece):
                out += chunk
        except (CorruptionError, TruncatedError) as exc:
            return bytes(out), type(exc).__name__, str(exc)
    return bytes(out), None, None


@needs_speedups
@requires("ncompress")
@pytest.mark.parametrize("piece", [1, 4096, -1])
def test_z_uses_the_kernel_and_reads_the_same(piece: int) -> None:
    make = kernels.lzw(frozenset(), isolated=False)
    assert make is not None
    assert isinstance(make(), rust.LzwDecompressor)
    data = (bytes(range(256)) * 50 + b"text " * 30000) * 3
    raw = make_unix_compress(data)
    # 1-byte reads are slow, so they read the first 1500 bytes, damaged inside them.
    window = 1500 if piece == 1 else len(raw)
    base = raw[:window]
    cases = [base, base[:-7], raw[:2], raw[:3]]
    damaged = []
    for at in (300, 500, 1100):
        bad = bytearray(base)
        bad[at] ^= 0xFF
        damaged.append(bytes(bad))
    for case in cases + damaged:
        assert _read_z(case, None, piece) == _read_z(case, OFF, piece)
    for case in damaged:
        # Each damaged case reaches a bad code, so the error path is compared.
        assert _read_z(case, OFF, piece)[1] == "CorruptionError"
    if piece != 1:
        assert _read_z(raw, None, piece)[0] == data


@needs_speedups
@requires("ncompress")
def test_z_seeks_back_through_clear_points_with_the_kernel() -> None:
    """A seekable stream records CLEAR points and restarts at one on a seek back:
    the kernel's offsets give the same points and the same bytes."""
    rng = random.Random(3)
    data = b"the quick brown fox " * 20_000 + rng.randbytes(300_000)
    raw = make_unix_compress(data)
    for config in (None, OFF):
        with open_stream(
            io.BytesIO(raw),
            format=StreamFormat("Z"),
            seekable=True,
            config=config,
        ) as stream:
            assert stream.read() == data
            for at in (650_000, 123_456, 7, 699_999):
                stream.seek(at)
                assert stream.read(1000) == data[at : at + 1000]


@requires("archivey_legacy_formats")
@requires("ncompress")
@pytest.mark.parametrize("twin", [False, True], ids=["kernel", "twin"])
def test_a_finished_z_decoder_is_not_fed_again(twin: bool) -> None:
    """The decoder contract: ``needs_input`` false means ``decompress(b"")`` may be
    called. The format has no end mark, so the decoder reaches ``eof`` only once the
    input ends (``end_input()``); at its end the kernel takes no more calls
    (``decompress`` raises ``EOFError``), and a stream read past the end returns
    ``b""``."""
    if not twin and not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    data = b"read me to the end " * 3000
    raw = make_unix_compress(data)
    make = lzw_twin.Decompressor if twin else _lzw_kernel()
    decoder = UnixCompressDecompressor(make, None)
    out = decoder.decompress(raw)
    while not decoder.needs_input:
        out += decoder.decompress(b"")
    assert not decoder.eof
    decoder.end_input()
    while not decoder.eof:
        out += decoder.decompress(b"")
    assert out == data
    assert not decoder.needs_input
    config = OFF if twin else None
    with open_stream(
        io.BytesIO(raw), format=StreamFormat("Z"), config=config
    ) as stream:
        assert stream.read() == data
        assert stream.read() == b""


@pytest.mark.parametrize("twin", [False, True], ids=["kernel", "twin"])
def test_a_zero_byte_bcj2_read_reads_no_input(twin: bool) -> None:
    """``read(0)`` decodes nothing and reads no input; a later read still runs the
    end check. With an error held, ``read(0)`` raises it."""
    if not twin and not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    make = kernels.bcj2(EXCLUDED if twin else frozenset(), isolated=False).Decompressor
    main = io.BytesIO(b"x")
    d = make(main, io.BytesIO(), io.BytesIO(), io.BytesIO(), out_size=0)
    assert d.read(0) == b""
    assert main.tell() == 0
    with pytest.raises(CorruptionError, match="BCJ2 main stream has bytes past"):
        d.read()
    with pytest.raises(CorruptionError, match="BCJ2 main stream has bytes past"):
        d.read(0)


class _InterruptedOnce(io.BytesIO):
    """A stream whose ``at``-th read raises ``KeyboardInterrupt``."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._reads = 0
        self._at = at

    def read(self, n: int | None = -1, /) -> bytes:
        self._reads += 1
        if self._reads == self._at:
            raise KeyboardInterrupt
        return super().read(n)


@pytest.mark.parametrize("twin", [False, True], ids=["kernel", "twin"])
@pytest.mark.parametrize("which", range(4), ids=["main", "call", "jump", "rc"])
def test_an_interrupted_bcj2_input_read_stops_the_decoder(
    twin: bool, which: int
) -> None:
    """An interrupt in an input's ``read()`` is kept like any error: later reads give
    a prefix of the output and then raise it again, and never decode on from the
    half-done step."""
    if not twin and not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    size = 200_000
    streams = bcj2_encode(random.Random(4), size)
    make = kernels.bcj2(EXCLUDED if twin else frozenset(), isolated=False).Decompressor
    data = make(*(io.BytesIO(s) for s in streams), out_size=size).read()
    assert len(data) == size
    inputs: list[io.BytesIO] = [io.BytesIO(s) for s in streams]
    # The second read lands mid-output for ``main``; ``rc`` is read once only.
    inputs[which] = _InterruptedOnce(streams[which], at=1 if which == 3 else 2)
    d = make(*inputs, out_size=size)
    out = bytearray()
    interrupts = 0
    for _ in range(200):
        try:
            chunk = d.read(4096)
        except KeyboardInterrupt:
            interrupts += 1
            if interrupts == 3:
                break
            continue
        if not chunk:
            break
        out += chunk
    # The interrupt comes back on each later read, from the end check when it came
    # there (``call`` and ``jump`` are read for the last time by the check).
    assert interrupts == 3
    assert data.startswith(out)


def _params(fn: Callable[..., object]) -> list[tuple[str, object, object]]:
    return [
        (p.name, p.kind, p.default) for p in inspect.signature(fn).parameters.values()
    ]


@requires("archivey_legacy_formats")
def test_the_switch_gives_the_same_signature_on_both_sides() -> None:
    """A constructor from the switch has its parameters, names, kinds and defaults,
    whichever side it is: a wrong keyword fails on both."""
    if not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    for build in (
        lambda e: kernels.zipcrypto(e).Decryptor,
        lambda e: kernels.filters(e, isolated=False).Arm64Decoder,
        lambda e: kernels.filters(e, isolated=False).RiscvDecoder,
        lambda e: kernels.lzw(e, isolated=False) or lzw_twin.Decompressor,
        lambda e: kernels.bcj2(e, isolated=False).Decompressor,
    ):
        assert _params(build(frozenset())) == _params(build(EXCLUDED))
    with pytest.raises(TypeError):
        make = kernels.lzw(frozenset(), isolated=False)
        assert make is not None
        make(out_size=3)  # type: ignore[call-arg]


@pytest.mark.parametrize("excluded", [frozenset(), EXCLUDED], ids=["rust", "python"])
def test_a_zipcrypto_decryptor_takes_a_buffer_password_by_keyword(
    excluded: frozenset[OptionalLibrary],
) -> None:
    """As ``ZipCryptoFactory`` types it: ``password=``, any buffer."""
    make = kernels.zipcrypto(excluded).Decryptor
    want = make(b"key").decrypt(b"abc")
    assert make(password=bytearray(b"key")).decrypt(b"abc") == want
    assert make(password=memoryview(b"key")).decrypt(b"abc") == want


def test_the_child_does_not_send_lzx_buffered_input() -> None:
    """The worker reports no ``unused_data``: LZX's getter copies its buffered input,
    and no proxy reads it."""
    archivey_speedups = deps.archivey_speedups.load()
    if archivey_speedups is None:
        pytest.skip("needs archivey-speedups")
    worker = decoder_worker._Codecs(archivey_speedups)
    worker.build("lzx.Decompressor", [15], {"output_size": 5})
    assert "unused_data" not in worker.report()


def _z_with_a_bad_last_code() -> tuple[bytes, bytes]:
    """A widening 9-bit ``.Z`` stream whose last code is bad, and its clean data. The
    table fills near the end, so the bad code is met by the final pass, after it has
    decoded the bytes before it."""
    from tests.lzw_util import lzw_compress

    data = random.Random(8).randbytes(280)
    raw = bytearray(lzw_compress(data, 9, block_mode=True, nine_bit_widens=True))
    raw[-1] ^= 0x80
    return bytes(raw), data


@requires("archivey_legacy_formats")
@pytest.mark.parametrize("twin", [False, True], ids=["kernel", "twin"])
def test_a_bad_code_met_by_the_final_pass_still_raises(
    twin: bool, tmp_path: Path
) -> None:
    """The final pass hands back the bytes before a bad code, and the decoder stays
    open until the error raises: on the next call, through the stream, and through
    ``open_archive``."""
    if not twin and not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    raw, data = _z_with_a_bad_last_code()
    make = lzw_twin.Decompressor if twin else _lzw_kernel()
    d = make()
    out = d.decompress(raw) + d.flush()
    assert out and data.startswith(out)
    assert not d.eof
    with pytest.raises(CorruptionError, match="invalid code"):
        d.flush()
    config = OFF if twin else None
    with open_stream(
        io.BytesIO(raw), format=StreamFormat("Z"), config=config
    ) as stream:
        got = b""
        with pytest.raises(CorruptionError, match="invalid code"):
            while chunk := stream.read(100):
                got += chunk
        assert got == out
    path = tmp_path / "data.bin.Z"
    path.write_bytes(raw)
    with open_archive(path, config=config) as archive:
        member = archive.members()[0]
        with pytest.raises(CorruptionError, match="invalid code"):
            archive.read(member)


def _z_points(make: Callable[..., object], raw: bytes) -> tuple[bytes, list]:
    decoder = UnixCompressDecompressor(make, None)  # type: ignore[arg-type]
    out = bytearray()
    points = []
    for start in range(0, len(raw), 5000):
        out += decoder.decompress(raw[start : start + 5000], 7000)
        points += decoder.block_starts()
        while not decoder.needs_input:
            out += decoder.decompress(b"", 7000)
            points += decoder.block_starts()
    decoder.end_input()
    while not decoder.eof:
        out += decoder.decompress(b"")
        points += decoder.block_starts()
    return bytes(out), points


@needs_speedups
@requires("ncompress", "archivey_legacy_formats")
def test_z_clear_points_match_and_restart_with_the_kernel() -> None:
    rng = random.Random(3)
    # Text, then random bytes: the ratio drops, so compress writes CLEAR codes.
    data = b"the quick brown fox " * 20_000 + rng.randbytes(300_000)
    raw = make_unix_compress(data)
    make = _lzw_kernel()
    out, points = _z_points(make, raw)
    assert out == data
    assert (out, points) == _z_points(lzw_twin.Decompressor, raw)
    assert len(points) >= 2  # the CLEARs
    for point in points:
        restarted = UnixCompressDecompressor(make, point)
        got = restarted.decompress(raw[point.input_offset :])
        while not restarted.needs_input:
            got += restarted.decompress(b"")
        restarted.end_input()
        while not restarted.eof:
            got += restarted.decompress(b"")
        assert got == data[point.output_offset :]


def _drive_lzw(d: kernels.LzwDecompressor, data: bytes, cap: int) -> tuple:
    """Pass all of ``data`` with output capped at ``cap``, then call ``flush()``
    twice uncapped and ``decompress()`` once more: the bytes, the CLEAR offsets,
    each call's error, and which calls returned output."""
    out = bytearray()
    units: list = []
    events: list = []

    def call(step: Callable[[], bytes]) -> bool:
        try:
            got = step()
        except (CorruptionError, UnsupportedFeatureError, ValueError, EOFError) as exc:
            events.append((type(exc).__name__, str(exc)))
            return False
        out.extend(got)
        units.extend(d.clear_offsets)
        events.append(("ok", bool(got)))
        return True

    # One capped call leaves most of the stream for flush().
    call(lambda: d.decompress(data, cap))
    for step in (d.flush, d.flush, lambda: d.decompress(b"x")):
        call(step)
    errors = [e for e in events if e[0] != "ok"]
    return bytes(out), units, errors, events[-3:]


@needs_speedups
@requires("ncompress", "archivey_legacy_formats")
def test_lzw_bad_code_inside_flush_raises_from_the_next_call() -> None:
    """A bad code met by ``flush()`` after some output: ``flush()`` returns that
    output and the next call raises, in the kernel and its Python twin alike."""
    make = _lzw_kernel()
    rng = random.Random(11)
    inside_flush = 0
    for _ in range(200):
        data = b"".join(
            rng.choice((b"abc", b"hello ", bytes([rng.randrange(256)])))
            for _ in range(rng.randint(50, 3000))
        )
        bad = bytearray(make_unix_compress(data))
        for _ in range(rng.randint(1, 3)):
            bad[rng.randrange(3, len(bad))] ^= rng.randrange(1, 256)
        cap = rng.choice((1, 50, 1000))
        rust = _drive_lzw(make(), bytes(bad), cap)
        python = _drive_lzw(lzw_twin.Decompressor(), bytes(bad), cap)
        assert rust[:3] == python[:3]
        first_flush, second_flush, _ = rust[3]
        if first_flush == ("ok", True) and second_flush[0] != "ok":
            inside_flush += 1
    assert inside_flush > 0


@requires("archivey_legacy_formats")
@pytest.mark.parametrize("twin", [False, True], ids=["kernel", "twin"])
def test_lzw_drained_to_eof_raises_a_bad_code_one_flush_returns(twin: bool) -> None:
    """The archivey-speedups README's example: ``flush()`` called until ``eof`` raises
    a bad code that one ``flush()`` passes over, returning the output before it."""
    if not twin and not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    raw, data = _z_with_a_bad_last_code()
    make = lzw_twin.Decompressor if twin else _lzw_kernel()
    d = make()
    out = d.decompress(raw)
    with pytest.raises(CorruptionError, match="invalid code"):
        while not d.eof:
            out += d.flush()
    assert out and data.startswith(out)


class _OtherByteArray(bytearray):
    """A ``bytearray`` whose ``__bytes__`` gives other bytes than its buffer."""

    def __bytes__(self) -> bytes:
        return b"\x11\x00\x00"


@needs_speedups
def test_an_isolated_kernel_reads_a_buffer_as_its_own_bytes() -> None:
    """A decoder child gets the buffer's own bytes, as the in-process kernel and
    the twin read them, never ``__bytes__``."""
    data = random.Random(3).randbytes(64)
    for isolated in (False, True):
        decoder = kernels.filters(frozenset(), isolated=isolated).Arm64Decoder()
        try:
            got = decoder.decode(_OtherByteArray(data)) + decoder.flush()
        finally:
            close = getattr(decoder, "close", None)
            if close is not None:
                close()
        twin = filters_twin.Arm64Decoder()
        assert got == twin.decode(data) + twin.flush(), isolated
    block = _OtherByteArray(b"\x00" * 4)  # damaged as its own bytes
    outcomes = []
    for isolated in (False, True):
        module = kernels.decoding_kernels("lzo1x", frozenset(), isolated=isolated)
        assert module is not None
        decode = rust.lzo1x_decompress(module)
        try:
            outcomes.append(("ok", decode(block, max_size=64)))
        except CorruptionError as exc:
            outcomes.append(("corrupt", str(exc)))
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][0] == "corrupt"


@needs_speedups
def test_lzo_kernel_matches_python_on_damaged_blocks() -> None:
    """Every damaged or cut block gives the same bytes or the same error message
    as the Python decoder, at an exact size and at a larger SquashFS-style one."""
    kernel = lzo1x_decompressor(frozenset(), IN_PROCESS)
    assert kernel is not lzo1x_decompress_python
    rng = random.Random(7)
    for _ in range(3000):
        bad = bytearray(_LZO_BLOCK)
        for _ in range(rng.randint(1, 3)):
            bad[rng.randrange(len(bad))] = rng.randrange(256)
        if rng.random() < 0.3:
            bad = bad[: rng.randrange(len(bad))]
        for limit in (1000, 1050, 0):
            results = []
            for decode in (kernel, lzo1x_decompress_python):
                try:
                    results.append(("ok", decode(bytes(bad), limit)))
                except LzoError as exc:
                    results.append(("error", str(exc)))
            assert results[0] == results[1], bytes(bad).hex()


@needs_speedups
@pytest.mark.parametrize("damage", [None, 60, 400, -20])
def test_lzop_uses_the_kernel_and_reads_the_same(damage: int | None) -> None:
    data = LZOP_DATA
    raw = bytearray(LZOP_TEXT.read_bytes())
    if damage is not None:
        raw[damage] ^= 0x55
    results = []
    for config in (None, PYTHON_LZO):
        try:
            with open_stream(io.BytesIO(bytes(raw)), config=config) as stream:
                results.append(("ok", stream.read()))
        except (CorruptionError, TruncatedError) as exc:
            results.append((type(exc).__name__, str(exc)))
    assert results[0] == results[1]
    assert (results[0] == ("ok", data)) is (damage is None)


@needs_speedups
@pytest.mark.parametrize("name", ["lzo.sqfs", "lzo1x-1.sqfs"])
def test_squashfs_lzo_uses_the_kernel_and_reads_the_same(name: str) -> None:
    path = Path(__file__).parent / "fixtures" / "squashfs" / name
    results = []
    for config in (None, PYTHON_LZO):
        with open_archive(path, config=config) as reader:
            results.append(
                {m.name: reader.read(m) for m in reader.members() if m.is_file}
            )
    assert results[0] == results[1]
    assert results[0]


@needs_speedups
@pytest.mark.parametrize("name", ["hfs-ULFO.dmg", "apfs-ULFO.dmg", "hfs-UDZO.dmg"])
def test_dmg_uses_the_kernels_and_reads_the_same(name: str) -> None:
    """The real kernels read every file the Python decoders read, ``compressed.txt``
    (LZVN in its resource fork) included."""
    path = DMG_FIXTURES / name
    assert decoder("lzfse", frozenset(), isolated=False) is not lzfse_decompress
    assert _read_all(path) == _read_all(path, OFF)


def _damaged_lzfse_runs_fail_the_same_way(
    config: ArchiveyConfig | None, seed: int, flips: int
) -> None:
    """Flip one bit inside one of ``hfs-ULFO.dmg``'s LZFSE runs, ``flips`` times: a
    read with ``config`` gives the same bytes or error as the Python decoder."""
    from tests.dmg_build import LZFSE, blkx_tables

    path = DMG_FIXTURES / "hfs-ULFO.dmg"
    raw = path.read_bytes()
    runs = [
        (off, length)
        for _crc, table in blkx_tables(path)
        for kind, _sectors, off, length in table
        if kind == LZFSE
    ]
    rng = random.Random(seed)
    differing = 0
    for _ in range(flips):
        bad = bytearray(raw)
        off, length = rng.choice(runs)
        at = off + rng.randrange(length)
        bad[at] ^= 1 << rng.randrange(8)
        results = []
        for each in (config, OFF):
            try:
                with open_archive(io.BytesIO(bytes(bad)), config=each) as reader:
                    got = {
                        m.name: reader.read(m) for m in reader.members() if m.is_file
                    }
                results.append(("ok", got))
            except (CorruptionError, TruncatedError, UnsupportedFeatureError) as exc:
                results.append((type(exc).__name__, str(exc)))
        assert results[0] == results[1], at
        differing += results[0][0] != "ok"
    assert differing


@needs_speedups
def test_damaged_lzfse_runs_fail_the_same_way() -> None:
    """Damage inside the image's LZFSE runs gives the same error with the kernel as
    with the Python decoder."""
    _damaged_lzfse_runs_fail_the_same_way(None, seed=5, flips=30)


# ── LZX (CAB) ─────────────────────────────────────────────────────────────────────────


def _lzx(excluded: LibrariesOff, *, isolated: bool) -> object | None:
    """archivey-speedups' LZX, as the CAB reader asks for it, or ``None``."""
    return kernels.for_plugin(
        "lzx", excluded, isolated=isolated, lease=kernels.KernelLease()
    )


def _cab_results(raw: bytes, config: ArchiveyConfig | None, order: list[str]) -> list:
    """Each member read in ``order``: its bytes, or the error it raised."""
    results: list = []
    try:
        reader = open_archive(io.BytesIO(raw), config=config)
    except ArchiveyError as exc:
        return [(type(exc).__name__, str(exc))]
    with reader:
        for name in order:
            try:
                results.append(reader.read(name))
            except ArchiveyError as exc:
                results.append((type(exc).__name__, str(exc)))
    return results


def _lzx_cabs() -> list[tuple[str, bytes, list[str]]]:
    """Cabinets of one LZX folder each: windows, block types, E8, with and without
    block checksums, blocks shorter and longer than a frame."""
    rng = random.Random(23)
    text = b"".join(b"line %d of the cabinet\n" % i for i in range(9000))
    code = bytes(rng.choice([0xE8, 0x00, 0x01, 0xFF, 0x90]) for _ in range(70000))
    files = [
        CabFile("a.txt", text),
        CabFile("b.bin", rng.randbytes(40000)),
        CabFile("c.exe", code),
    ]
    names = [f.name for f in files]
    cabs = []
    for window, blocks, e8, checksums in (
        (15, ("verbatim",), 0, True),
        (16, ("aligned", "uncompressed"), 0, False),
        (17, ("verbatim", "uncompressed", "aligned"), 12_000_000, True),
        (21, ("verbatim",), 12_000_000, False),
    ):
        encoder = LzxEncoder(
            window_bits=window, blocks=blocks, block_size=20001, e8_file_size=e8
        )
        folder = CabFolder("lzx", window, encoder, checksums=checksums)
        cabs.append((f"lzx-{window}", write_cab(files, [folder]), names))
    return cabs


@requires("archivey_package_formats")
@needs_speedups
def test_cab_lzx_uses_the_kernel_and_reads_the_same() -> None:
    """Every member of clean, damaged and cut cabinets gives the same bytes or the
    same error with the kernel as with the Python decoder, in order and backwards.
    A damaged block whose checksum fails raises from the frame that needs it, though
    the kernel was given that block earlier."""
    assert _lzx(frozenset(), isolated=False) is not None
    rng = random.Random(29)
    for _, raw, names in _lzx_cabs():
        start = raw.index(b"a.txt\0") + 32  # past the file table, into the blocks
        variants = [raw, raw[: len(raw) // 2], raw[: len(raw) - 3]]
        # Cut where a data block starts: the block table is short, so the folder has
        # no output size and the input ends at a frame the reader still asks for.
        variants += [raw[:at] for at, _ in _cab_blocks(raw)]
        for _ in range(25):
            bad = bytearray(raw)
            for _ in range(rng.randint(1, 3)):
                bad[rng.randrange(start, len(bad))] ^= rng.randrange(1, 256)
            variants.append(bytes(bad))
        for variant in variants:
            for order in (names, names[::-1]):
                assert _cab_results(variant, None, order) == _cab_results(
                    variant, OFF, order
                )


def test_cab_lzx_kernel_is_not_used_when_switched_off_or_no_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _fake(monkeypatch, lzx=2)
    assert _lzx(frozenset(), isolated=False) is not None
    assert _lzx(EXCLUDED, isolated=False) is None
    _child_kernels(monkeypatch, None)
    assert _lzx(frozenset(), isolated=True) is None
    _child_kernels(monkeypatch, module)
    assert _lzx(frozenset(), isolated=True) is not None
    _fake(monkeypatch, lzx=1)
    assert _lzx(frozenset(), isolated=False) is None


class _FakeLzx:
    """Stands in for ``archivey_speedups.lzx.Decompressor``: panics on any call."""

    built: ClassVar[int] = 0

    def __init__(self, window_bits: int, *, output_size: int | None = None) -> None:
        type(self).built += 1

    needs_input = True
    eof = False

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        raise PanicException("index out of bounds")

    flush = decompress


@requires("archivey_package_formats")
def test_a_panic_in_a_cab_lzx_read_is_corruption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _fake(monkeypatch, lzx=2)
    module.lzx = types.SimpleNamespace(Decompressor=_FakeLzx)
    monkeypatch.setattr(_FakeLzx, "built", 0)
    _, raw, names = _lzx_cabs()[0]
    with open_archive(io.BytesIO(raw)) as reader:
        with pytest.raises(CorruptionError, match="LZX decoder failed") as info:
            reader.read(names[0])
        assert isinstance(info.value.__cause__, PanicException)
    assert _FakeLzx.built
    isolated = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    for config in (OFF, isolated):
        _FakeLzx.built = 0
        with open_archive(io.BytesIO(raw), config=config) as reader:
            assert reader.read(names[0]).startswith(b"line 0 ")
        assert _FakeLzx.built == 0


def _cab_blocks(raw: bytes) -> list[tuple[int, int]]:
    """Each CFDATA block of a one-folder cabinet with no reserve: where its header
    starts, and its payload size."""
    first, count = struct.unpack_from("<IH", raw, 36)
    blocks, at = [], first
    for _ in range(count):
        stored = struct.unpack_from("<H", raw, at + 4)[0]
        blocks.append((at, stored))
        at += 8 + stored
    return blocks


@requires("archivey_package_formats")
@needs_speedups
@pytest.mark.parametrize("window", [15, 21])
def test_cab_lzx_unchecked_damage_before_a_failed_block_reads_the_same(
    window: int,
) -> None:
    """A block stored with checksum 0 is not checked, so damage in it reaches the
    decoder; the next block fails its checksum. Which error a member gets depends
    on whether the Python decoder pulls the failed block before it meets the
    damage, and the kernel must decide the same way."""
    text = b"".join(b"line %d\n" % i for i in range(30000))
    files = [CabFile("a", text[:66536]), CabFile("b", text[66536:])]
    encoder = LzxEncoder(
        window_bits=window, blocks=("verbatim", "uncompressed"), block_size=9000
    )
    raw = write_cab(files, [CabFolder("lzx", window, encoder)])
    blocks = _cab_blocks(raw)
    differ = 0
    for failed in range(1, len(blocks)):
        unchecked, size = blocks[failed - 1]
        for back in (1, 2, 3, 5, 9, 17, 255, size // 2, size - 1):
            if not 0 < back <= size:
                continue
            bad = bytearray(raw)
            bad[unchecked : unchecked + 4] = bytes(4)
            bad[unchecked + 8 + size - back] ^= 0x40
            bad[blocks[failed][0]] ^= 1
            for order in (["a", "b"], ["b", "a"]):
                kernel = _cab_results(bytes(bad), None, order)
                python = _cab_results(bytes(bad), OFF, order)
                differ += kernel != python
    assert differ == 0


# ── BCJ2 ──────────────────────────────────────────────────────────────────────────────


def _bcj2_calls(
    streams: tuple[bytes, ...], size: int, excluded: frozenset, reads: list[int]
) -> list:
    """Each read of ``reads`` (then a seek back and one read): its bytes, or the
    error it raised. Reads go on after an error, as a caller may."""
    stream = Bcj2DecoderStream(
        *(io.BytesIO(s) for s in streams),
        unpack_size=size,
        excluded=excluded,
        isolated=False,
    )
    results: list = []

    def call(step: Callable[[], object]) -> None:
        try:
            results.append(step())
        except ArchiveyError as exc:
            results.append((type(exc).__name__, str(exc)))

    for n in reads:
        call(lambda n=n: stream.read(n))
    call(lambda: stream.seek(0))
    call(lambda: stream.read(reads[0]))
    return results


def _bcj2_cases(rng: random.Random) -> list[tuple[tuple[bytes, ...], int]]:
    """Valid BCJ2 streams, and the same cut short, with bytes added, or with a
    range-coder byte changed; and a declared size off from the streams'."""
    cases = []
    for case in range(60):
        size = rng.choice((0, 1, 5, 1000, 70_000, 200_000))
        streams = list(bcj2_encode(rng, size))
        out_size = size
        which, how = rng.randrange(4), case % 5
        s = streams[which]
        if how == 1 and s:
            streams[which] = s[: rng.randrange(len(s))]
        elif how == 2:
            streams[which] = s + rng.randbytes(rng.randint(1, 5))
        elif how == 3 and len(streams[3]) > 5:
            rc = bytearray(streams[3])
            rc[rng.randrange(5, len(rc))] ^= 1 << rng.randrange(8)
            streams[3] = bytes(rc)
        elif how == 4:
            out_size = rng.choice((size + 1000, max(0, size - 50)))
        cases.append((tuple(streams), out_size))
    return cases


@needs_speedups
def test_bcj2_uses_the_kernel_and_reads_the_same() -> None:
    """Every read gives the same bytes or raises the same error with the kernel as
    with the Python decoder, at the same read: the kernel hands back the bytes
    before an error first, and the wrapper raises the error from that read."""
    assert kernels.bcj2(frozenset(), isolated=False).library is not None
    rng = random.Random(31)
    for streams, size in _bcj2_cases(rng):
        reads = [rng.choice((1, 100, 4096, 65536, 300_000)) for _ in range(8)]
        kernel = _bcj2_calls(streams, size, frozenset(), reads)
        python = _bcj2_calls(streams, size, EXCLUDED, reads)
        assert kernel == python


def test_bcj2_kernel_is_not_used_when_switched_off_or_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake(monkeypatch, bcj2=1)
    assert kernels.bcj2(frozenset(), isolated=False).library is not None
    assert kernels.bcj2(EXCLUDED, isolated=False).library is None
    assert kernels.bcj2(frozenset(), isolated=True).library is None
    _fake(monkeypatch, bcj2=0)
    assert kernels.bcj2(frozenset(), isolated=False).library is None


class _FakeBcj2:
    """Stands in for ``archivey_speedups.bcj2.Decompressor``: panics on a read."""

    built: ClassVar[int] = 0
    calls: ClassVar[int] = 0
    eof = False
    decoded = total_out = 0
    total_in = (0, 0, 0, 0)

    def __init__(self, *streams: object, out_size: int) -> None:
        type(self).built += 1

    def read(self, max_length: int = -1) -> bytes:
        type(self).calls += 1
        raise PanicException("index out of bounds")


def test_a_panic_in_a_bcj2_read_is_corruption_and_refuses_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _fake(monkeypatch, bcj2=1)
    module.bcj2 = types.SimpleNamespace(Decompressor=_FakeBcj2)
    monkeypatch.setattr(_FakeBcj2, "calls", 0)
    streams = bcj2_encode(random.Random(1), 1000)
    stream = Bcj2DecoderStream(
        *(io.BytesIO(s) for s in streams),
        unpack_size=1000,
        excluded=frozenset(),
        isolated=False,
    )
    with pytest.raises(CorruptionError, match="BCJ2 decoder failed") as info:
        stream.read(10)
    assert isinstance(info.value.__cause__, PanicException)
    with pytest.raises(CorruptionError) as again:
        stream.read(10)
    _assert_raised_again(again.value, info.value)
    assert _FakeBcj2.calls == 1
    python = Bcj2DecoderStream(
        *(io.BytesIO(s) for s in streams),
        unpack_size=1000,
        excluded=frozenset(),
        isolated=True,
    )
    assert len(python.read(1000)) == 1000


class _FailingInput(io.BytesIO):
    """An input stream whose reads raise ``OSError`` from ``at`` on."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._at = at

    def read(self, n: int | None = -1, /) -> bytes:
        if self.tell() >= self._at:
            raise OSError("input went away")
        left = self._at - self.tell()
        return super().read(left if n is None or n < 0 else min(n, left))


def _bcj2_failing_calls(
    streams: tuple[bytes, ...], which: int, excluded: frozenset
) -> list:
    """Reads of a stream whose input ``which`` fails halfway: each read's size, or
    the error it raised and whether it is the first error raised again."""
    inputs = [io.BytesIO(s) for s in streams]
    inputs[which] = _FailingInput(streams[which], len(streams[which]) // 2)
    stream = Bcj2DecoderStream(
        *inputs, unpack_size=200_000, excluded=excluded, isolated=False
    )
    results: list = []
    first: Exception | None = None
    for _ in range(10):
        try:
            results.append(len(stream.read(30_000)))
        except OSError as exc:
            first = first or exc
            results.append((type(exc).__name__, str(exc), exc is first))
    return results


@pytest.mark.parametrize("which", range(4))
def test_bcj2_input_error_raises_the_same_and_again_after(which: int) -> None:
    """An input's ``OSError`` stops decoding as a decode error does: the reads after
    it raise the same error object, with the kernel and with the Python decoder."""
    streams = bcj2_encode(random.Random(5), 200_000)
    python = _bcj2_failing_calls(streams, which, EXCLUDED)
    errors = [r for r in python if isinstance(r, tuple)]
    assert len(errors) > 1
    assert all(again for *_, again in errors)
    if kernels.bcj2(frozenset(), isolated=False).library is not None:
        assert _bcj2_failing_calls(streams, which, frozenset()) == python


class _CountingBcj2:
    """Stands in for ``archivey_speedups.bcj2.Decompressor``: returns zeros and
    records the largest read."""

    largest: ClassVar[int] = 0
    eof = False
    total_in = (0, 0, 0, 0)

    def __init__(self, *streams: object, out_size: int) -> None:
        self._size = out_size
        self.decoded = self.total_out = 0

    def read(self, max_length: int = -1) -> bytes:
        n = self._size - self.total_out
        if max_length >= 0:
            n = min(n, max_length)
            type(self).largest = max(type(self).largest, max_length)
        self.total_out += n
        self.decoded = self.total_out
        self.eof = self.total_out == self._size
        return bytes(n)


def test_bcj2_kernel_seek_forward_decodes_one_block_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long forward seek on the kernel path holds one block of output at a time,
    as the Python path does, not the whole gap."""
    module = _fake(monkeypatch, bcj2=1)
    module.bcj2 = types.SimpleNamespace(Decompressor=_CountingBcj2)
    monkeypatch.setattr(_CountingBcj2, "largest", 0)
    size = 50 * _BCJ2_BLOCK
    stream = Bcj2DecoderStream(
        *(io.BytesIO() for _ in range(4)),
        unpack_size=size,
        excluded=frozenset(),
        isolated=False,
    )
    assert stream.seek(size - 10) == size - 10
    assert stream.read(100) == bytes(10)
    assert 0 < _CountingBcj2.largest <= _BCJ2_BLOCK


# ── In the decoder child (NATIVE_DECODERS) ────────────────────────────────────────────

ISOLATED_CONFIG = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)


@pytest.fixture
def child_builds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The kernel objects built in a decoder child, by their name in the package
    (``"lzo1x"``, ``"adc"``, ``"lzfse"`` or ``"lzvn"`` for each one-shot decode)."""
    built: list[str] = []
    build = kernel_child.ChildCodecs.build
    one_shot = kernel_child.ChildBlockDecompress.__call__

    def spy_build(
        self: kernel_child.ChildCodecs, name: str, *args: object, **kwargs: object
    ) -> object:
        built.append(name)
        return build(self, name, *args, **kwargs)

    def spy_one_shot(
        self: kernel_child.ChildBlockDecompress, block: bytes, **sizes: int
    ) -> bytes:
        built.append(self._kernel)
        return one_shot(self, block, **sizes)

    monkeypatch.setattr(kernel_child.ChildCodecs, "build", spy_build)
    monkeypatch.setattr(kernel_child.ChildBlockDecompress, "__call__", spy_one_shot)
    return built


@needs_speedups
@requires("ncompress")
def test_z_in_the_child_reads_the_same(child_builds: list[str]) -> None:
    data = (bytes(range(256)) * 50 + b"text " * 30000) * 3
    raw = make_unix_compress(data)
    cases = [raw, raw[:-7], raw[:3]]
    for at in (300, 500, 1100):
        bad = bytearray(raw)
        bad[at] ^= 0xFF
        cases.append(bytes(bad))
    for case in cases:
        assert _read_z(case, ISOLATED_CONFIG, 4096) == _read_z(case, OFF, 4096)
    assert _read_z(raw, ISOLATED_CONFIG, -1)[0] == data
    assert set(child_builds) == {"lzw.Decompressor"}


@requires("archivey_package_formats")
@needs_speedups
def test_cab_lzx_in_the_child_reads_the_same(child_builds: list[str]) -> None:
    rng = random.Random(31)
    for _, raw, names in _lzx_cabs()[:2]:
        start = raw.index(b"a.txt\0") + 32
        variants = [raw, raw[: len(raw) // 2]]
        for _ in range(4):
            bad = bytearray(raw)
            bad[rng.randrange(start, len(bad))] ^= rng.randrange(1, 256)
            variants.append(bytes(bad))
        for variant in variants:
            for order in (names, names[::-1]):
                assert _cab_results(variant, ISOLATED_CONFIG, order) == (
                    _cab_results(variant, OFF, order)
                )
    assert "lzx.Decompressor" in child_builds


@requires("archivey_package_formats")
@needs_speedups
def test_cab_lzx_failed_block_in_the_child_reads_the_same(
    child_builds: list[str],
) -> None:
    """A failed block's error comes from the frame that reads it, with the kernel in
    a child."""
    text = b"".join(b"line %d\n" % i for i in range(30000))
    files = [CabFile("a", text[:66536]), CabFile("b", text[66536:])]
    encoder = LzxEncoder(
        window_bits=15, blocks=("verbatim", "uncompressed"), block_size=9000
    )
    raw = write_cab(files, [CabFolder("lzx", 15, encoder)])
    blocks = _cab_blocks(raw)
    for failed in (1, len(blocks) // 2):
        unchecked, size = blocks[failed - 1]
        for back in (1, size // 2):
            bad = bytearray(raw)
            bad[unchecked : unchecked + 4] = bytes(4)
            bad[unchecked + 8 + size - back] ^= 0x40
            bad[blocks[failed][0]] ^= 1
            for order in (["a", "b"], ["b", "a"]):
                assert _cab_results(bytes(bad), ISOLATED_CONFIG, order) == (
                    _cab_results(bytes(bad), OFF, order)
                )
    assert "lzx.Decompressor" in child_builds


@needs_speedups
@pytest.mark.parametrize("name", ["riscv_lzma2.7z", "riscv_special_lzma2.7z"])
def test_7z_riscv_in_the_child_reads_the_same(
    name: str, child_builds: list[str]
) -> None:
    results = []
    for config in (ISOLATED_CONFIG, OFF):
        with open_archive(RISCV_7Z.with_name(name), config=config) as reader:
            results.append([reader.read(m) for m in reader.members()])
    assert results[0] == results[1]
    assert set(child_builds) == {"filters.RiscvDecoder"}


@needs_speedups
@pytest.mark.parametrize("damage", [None, 400])
def test_lzop_in_the_child_reads_the_same(
    damage: int | None, child_builds: list[str]
) -> None:
    raw = bytearray(LZOP_TEXT.read_bytes())
    if damage is not None:
        raw[damage] ^= 0x55
    results = []
    for config in (ISOLATED_CONFIG, PYTHON_LZO):
        try:
            with open_stream(io.BytesIO(bytes(raw)), config=config) as stream:
                results.append(("ok", stream.read()))
        except (CorruptionError, TruncatedError) as exc:
            results.append((type(exc).__name__, str(exc)))
    assert results[0] == results[1]
    assert (results[0] == ("ok", LZOP_DATA)) is (damage is None)
    assert set(child_builds) == {"lzo1x"}


@needs_speedups
@pytest.mark.parametrize("name", ["hfs-ULFO.dmg", "apfs-ULFO.dmg"])
def test_dmg_in_the_child_reads_the_same(name: str, child_builds: list[str]) -> None:
    """LZFSE runs and LZVN decmpfs chunks decode in the decoder child, to the same
    bytes as the Python decoders."""
    path = DMG_FIXTURES / name
    assert _read_all(path, ISOLATED_CONFIG) == _read_all(path, OFF)
    assert "lzfse" in child_builds
    assert set(child_builds) <= {"lzfse", "lzvn"}


@needs_speedups
@requires("archivey_legacy_formats")
def test_legacy_zip_members_read_the_same_through_the_zip_legacy_kernel(
    child_builds: list[str],
) -> None:
    """Each legacy method's member reads the same with the zip_legacy kernel, in this
    process and in the decoder child, as with the Python decoder; and so does a cut
    archive's error."""
    raw = _legacy_zip_bytes()
    expected = _read_bytes(raw, OFF)
    assert _read_bytes(raw) == expected
    assert _read_bytes(raw, ISOLATED_CONFIG) == expected
    assert "zip_legacy.Decompressor" in child_builds
    cut = raw[: len(raw) // 2]
    errors = []
    for config in (OFF, None, ISOLATED_CONFIG):
        try:
            _read_bytes(cut, config)
        except ArchiveyError as exc:
            errors.append((type(exc), str(exc)))
    assert len(errors) == 3
    assert errors[0] == errors[1] == errors[2]


def _ppmd_outcome(
    variant: int, stored: bytes, size: int | None, config: StreamConfig
) -> tuple[bytes, type | None, str]:
    """The bytes a PPMd stream (order 6, a 1 MiB model) gives in 1000-byte reads, and
    the error that ends them, if any."""
    model = (
        {"ppmd_order": 6, "ppmd_mem_size": 1 << 20}
        if variant == 8
        else {"properties": struct.pack("<BL", 6, 1 << 20)}
    )
    params = CodecParams(unpack_size=size, pack_size=len(stored), **model)
    out = bytearray()
    try:
        with open_codec_stream(
            Codec.PPMD, io.BytesIO(stored), params=params, config=config
        ) as stream:
            while piece := stream.read(1000):
                out += piece
    except ArchiveyError as exc:
        return bytes(out), type(exc), str(exc)
    return bytes(out), None, ""


_PPMD_KERNEL = StreamConfig(refuse_input_after_end=True)
_PPMD_CHILD = StreamConfig(
    refuse_input_after_end=True, process_isolation=ProcessIsolation.NATIVE_DECODERS
)
# pyppmd in this process, as 1.3.3 allows; a child per stream would be slower.
_PPMD_LIBRARY = StreamConfig(
    refuse_input_after_end=True,
    process_isolation=ProcessIsolation.NONE,
    excluded_libraries=frozenset({OptionalLibrary.ARCHIVEY_SPEEDUPS}),
)


@needs_speedups
@requires("pyppmd")
@pytest.mark.parametrize("variant", [7, 8])
def test_ppmd_kernel_agrees_with_pyppmd(variant: int) -> None:
    """Whole streams read the same with both. For a damaged one both give the same
    bytes, and the kernel raises wherever pyppmd does. It raises more: it checks the end
    as 7-Zip does (PPMd7's range code, any symbol in the place of PPMd8's end mark),
    and it calls a bad symbol damage where pyppmd only stops short."""
    import pyppmd

    rng = random.Random(41 + variant)
    refused_by_the_kernel_only = 0
    for case in range(250):
        data = b"".join(
            rng.choice((b"the quick ", b"brown fox\n", bytes([rng.randrange(256)]) * 9))
            for _ in range(rng.choice((0, 1, 5, 300, 3000)))
        )
        if variant == 7:
            encoder = pyppmd.Ppmd7Encoder(6, 1 << 20)
            stored = encoder.encode(data) + encoder.flush()
        else:
            encoder = pyppmd.Ppmd8Encoder(6, 1 << 20, 0)
            stored = encoder.encode(data) + encoder.flush(True)
        whole = _ppmd_outcome(variant, stored, len(data), _PPMD_KERNEL)
        assert whole == (data, None, ""), case
        assert _ppmd_outcome(variant, stored, len(data), _PPMD_LIBRARY) == whole, case
        bad = bytearray(stored)
        for _ in range(rng.randint(1, 3)):
            bad[rng.randrange(len(bad))] ^= 1 << rng.randrange(8)
        for name, damaged, size in (
            ("flipped", bytes(bad), len(data)),
            ("cut", stored[: rng.randrange(5, len(stored) + 1)], len(data)),
            ("tail", stored + rng.randbytes(rng.randint(1, 9)), len(data)),
            ("size too large", stored, len(data) + rng.randint(1, 300)),
            ("random", b"\0" + rng.randbytes(rng.choice((4, 60, 3000))), 5000),
        ):
            got, error, message = _ppmd_outcome(variant, damaged, size, _PPMD_KERNEL)
            library = _ppmd_outcome(variant, damaged, size, _PPMD_LIBRARY)
            # pyppmd can lose the last bytes before the error it raises itself.
            assert got == library[0] or (
                "Corrupted input data" in library[2] and got.startswith(library[0])
            ), (case, name)
            if library[1] is None and error is not None:
                refused_by_the_kernel_only += 1
                assert "after its end" in message or "no end mark" in message
            else:
                assert (error is None) == (library[1] is None), (case, name, library)
            assert error is None or issubclass(error, CorruptionError), (case, name)
    # About one in ten of the flips, most of them in a stream's last bytes.
    assert refused_by_the_kernel_only < 60


@needs_speedups
@requires("pyppmd")
@pytest.mark.parametrize("given", range(4))
def test_an_empty_ppmd8_member_cut_in_its_start_is_truncated(given: int) -> None:
    """The input ends before the range coder's four bytes. 7-Zip stores an empty file,
    so only another writer makes one."""
    raw = _ppmd_zip(_PPMD8[:given], b"")
    for config in (None, OFF):
        with pytest.raises(TruncatedError):
            _read_bytes(raw, config)


@needs_speedups
def test_ppmd_in_the_child_reads_the_same(child_builds: list[str]) -> None:
    for variant, stored in ((7, _PPMD7_1M), (8, _PPMD8)):
        size = len(_PPMD_DATA)
        for damaged in (stored, stored[:-9], stored + b"x", stored[:20] + stored[30:]):
            assert _ppmd_outcome(variant, damaged, size, _PPMD_CHILD) == (
                _ppmd_outcome(variant, damaged, size, _PPMD_KERNEL)
            )
        assert _ppmd_outcome(variant, stored, size, _PPMD_CHILD)[:2] == (
            _PPMD_DATA,
            None,
        )
    assert set(child_builds) == {"ppmd.Decompressor"}


@needs_speedups
@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="RLIMIT_AS is enforced on Linux"
)
@pytest.mark.parametrize("isolation", ["KNOWN_CRASHES", "NATIVE_DECODERS"])
def test_a_ppmd_model_past_the_address_space_is_a_shortage(isolation: str) -> None:
    # The limit leaves half the model's 1 GiB. It counts from what the process has, since
    # a free-threaded interpreter reserves over 1 GiB as it starts.
    script = f"""
import io, resource
from archivey.exceptions import ResourceUnavailableError
from archivey.config import ProcessIsolation
from archivey.internal.config import StreamConfig
from archivey.internal.streams.codecs import Codec, CodecParams, open_codec_stream
params = CodecParams(ppmd_order=6, ppmd_mem_size=1 << 30, unpack_size=10, pack_size=20)
config = StreamConfig(process_isolation=ProcessIsolation.{isolation})
with open("/proc/self/statm") as statm:
    limit = int(statm.read().split()[0]) * resource.getpagesize() + (512 << 20)
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
try:
    with open_codec_stream(
        Codec.PPMD, io.BytesIO(bytes(20)), params=params, config=config
    ) as stream:
        stream.read()
except ResourceUnavailableError as exc:
    assert "mem_size=1073741824" in str(exc), exc
    print("ok")
"""
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.stdout.strip() == "ok", done.stderr


def _brotli_outcome(
    data: bytes, config: StreamConfig, size: int
) -> tuple[bytes, type | None]:
    """The bytes a Brotli stream gives in reads of ``size``, and the error that ends
    them, if any."""
    out = bytearray()
    try:
        with open_codec_stream(Codec.BROTLI, io.BytesIO(data), config=config) as stream:
            while piece := stream.read(size):
                out += piece
    except ArchiveyError as exc:
        return bytes(out), type(exc)
    return bytes(out), None


@needs_speedups
@requires("brotli")
def test_brotli_kernel_agrees_with_the_brotli_package(child_builds: list[str]) -> None:
    """Good, damaged and cut streams, and ones with bytes after their end: the same
    error, or none, and the same bytes from the kernel, here and in a child, as from
    the ``brotli`` package. Before an error the two may give more or fewer of the same
    bytes, the kernel mostly more."""
    import brotli

    rng = random.Random(498)
    kernel = StreamConfig()
    library = StreamConfig(
        excluded_libraries=frozenset({OptionalLibrary.ARCHIVEY_SPEEDUPS})
    )
    child = StreamConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    errors = set()
    shorter = 0
    for case in range(120):
        data = b"".join(
            rng.choice((b"the quick ", b"brown fox\n", rng.randbytes(9)))
            for _ in range(rng.choice((0, 1, 5, 300, 9000)))
        )
        stored = brotli.compress(
            data, quality=rng.choice((0, 2, 5, 9)), lgwin=rng.choice((10, 16, 22, 24))
        )
        flipped = bytearray(stored)
        flipped[rng.randrange(len(stored))] ^= 1 << rng.randrange(8)
        for name, given in (
            ("whole", stored),
            ("flipped", bytes(flipped)),
            ("cut", stored[: rng.randrange(1, len(stored) + 1)]),
            ("tail", stored + rng.randbytes(rng.randint(1, 9))),
        ):
            size = rng.choice((-1, 100, 65536))
            expected, error = _brotli_outcome(given, library, size)
            got, kernel_error = _brotli_outcome(given, kernel, size)
            assert kernel_error is error, (case, name)
            assert got.startswith(expected) or expected.startswith(got), (case, name)
            assert error is not None or got == expected, (case, name)
            if len(got) < len(expected):
                shorter += 1
            if case % 10 == 0:
                assert _brotli_outcome(given, child, size) == (got, error)
            errors.add(error)
    assert errors == {None, CorruptionError, TruncatedError}
    assert shorter <= 3
    assert set(child_builds) == {"brotli.Decompressor"}


@needs_speedups
@requires("brotli")
@pytest.mark.parametrize("isolated", [False, True])
def test_bytes_after_a_brotli_stream_on_a_pipe_are_reported(isolated: bool) -> None:
    import brotli

    data = b"".join(b"line %d\n" % i for i in range(50_000))
    config = ISOLATED_CONFIG if isolated else None
    speedups = ["archivey_speedups"]
    stored = brotli.compress(data, quality=5)
    assert _read_brotli(stored, config, pipe=True) == (data, speedups, 0)
    assert _read_brotli(stored + b"after", config, pipe=True) == (data, speedups, 1)
    with pytest.raises(CorruptionError):
        _read_brotli(stored + b"after", OFF, pipe=True)


@needs_speedups
def test_lha_arj_and_zoo_fixtures_read_the_same_through_the_lzh_kernel(
    child_builds: list[str],
) -> None:
    """Every lhasa, ARJ and Zoo fixture reads the same with the LZH kernel, in this
    process and in the decoder child, as with the Python decoder."""
    paths = sorted(LHASA.glob("*.lz[hs]")) + sorted(ARJ_FIXTURES.glob("*.arj"))
    paths += sorted(ZOO_FIXTURES.glob("*.zoo"))
    assert len(paths) > 20
    for path in paths:
        try:
            expected: object = _read_all(path, OFF)
        except ArchiveyError as exc:
            expected = type(exc)
        for config in (None, ISOLATED_CONFIG):
            try:
                got: object = _read_all(path, config)
            except ArchiveyError as exc:
                got = type(exc)
            assert got == expected, (path.name, config)
    package = deps.archivey_speedups.load()
    assert package is not None
    # A released package older than the revision needed is not used.
    used = package.KERNELS["lzh"] >= _select.MIN_REVISIONS["lzh"]
    assert ("lzh.Decompressor" in child_builds) is used


@needs_speedups
def test_adc_dmg_in_the_child_reads_the_same(child_builds: list[str]) -> None:
    """ADC runs decode in the decoder child, to the same bytes as the Python
    decoder."""
    path = DMG_FIXTURES / "hfs-UDCO.dmg"
    assert _read_all(path, ISOLATED_CONFIG) == _read_all(path, OFF)
    assert set(child_builds) == {"adc"}


@needs_speedups
def test_damaged_lzfse_runs_in_the_child_fail_the_same_way(
    child_builds: list[str],
) -> None:
    """Damage inside an image's LZFSE runs gives the same error from the decoder
    child's kernel as from the Python decoder."""
    _damaged_lzfse_runs_fail_the_same_way(ISOLATED_CONFIG, seed=6, flips=8)
    assert "lzfse" in child_builds


def test_a_panic_in_the_child_is_reported_as_one() -> None:
    """PyO3's panic is a ``BaseException`` the worker would not report, so its host
    raises ``KernelPanic``; the parent rebuilds that as ``ChildPanic``, which the
    wrappers take for a panic: ``CorruptionError``, and every later call refused."""

    class _Kernel:
        def decode(self, data: bytes) -> bytes:
            raise PanicException("index out of bounds")

    module = types.SimpleNamespace(
        filters=types.SimpleNamespace(Arm64Decoder=lambda start: _Kernel())
    )
    host = decoder_worker._Codecs(module)
    host.build("filters.Arm64Decoder", [0], {})
    with pytest.raises(decoder_worker.KernelPanic) as raised:
        host.decode(b"\0" * 8)
    payload = decoder_worker.error_payload(raised.value)
    rebuilt = rebuild_error(payload, kernel_child._ERRORS)
    assert isinstance(rebuilt, kernel_child.ChildPanic)
    assert kernels.is_panic(rebuilt)

    class _Proxy:
        calls = 0

        def decode(self, data: bytes) -> bytes:
            self.calls += 1
            raise rebuild_error(payload, kernel_child._ERRORS)

        def flush(self) -> bytes:
            return b""

    proxy = _Proxy()
    stand_in = types.SimpleNamespace(
        filters=types.SimpleNamespace(Arm64Decoder=lambda start: proxy),
        TruncatedDataError=kernel_child.ChildTruncatedDataError,
        CorruptDataError=kernel_child.ChildCorruptDataError,
        UnsupportedDataError=kernel_child.ChildUnsupportedDataError,
    )
    branch = rust.Arm64Decoder(stand_in, 0)  # type: ignore[arg-type]
    with pytest.raises(CorruptionError, match="ARM64 decoder failed") as info:
        branch.decode(b"\0" * 8)
    assert isinstance(info.value.__cause__, kernel_child.ChildPanic)
    with pytest.raises(CorruptionError) as again:
        branch.flush()
    _assert_raised_again(again.value, info.value)
    assert proxy.calls == 1


def test_the_childs_codec_errors_are_rebuilt_as_the_packages() -> None:
    for name, kind in (
        ("CorruptDataError", kernel_child.ChildCorruptDataError),
        ("TruncatedDataError", kernel_child.ChildTruncatedDataError),
        ("UnsupportedDataError", kernel_child.ChildUnsupportedDataError),
        ("CodecError", kernel_child.ChildCodecError),
    ):
        error = type(name, (ValueError,), {"__module__": "_speedups"})("bad code 7")
        rebuilt = rebuild_error(
            decoder_worker.error_payload(error), kernel_child._ERRORS
        )
        assert type(rebuilt) is kind
        assert str(rebuilt) == "bad code 7"
        assert isinstance(rebuilt, kernel_child.ChildCodecs.CodecError)


@pytest.mark.parametrize("how", ["no child", "start fails", "import fails"])
def test_no_child_means_the_python_twin(
    how: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """When no child can run archivey-speedups, the Python twin decodes in this
    process: it is not native, so NATIVE_DECODERS' promise holds. The failure is
    remembered, so later streams start no child to see it fail again."""
    _fake(monkeypatch, lzw=1)
    monkeypatch.setattr(kernel_child, "_table", [])
    monkeypatch.setattr(kernel_child, "_failed", [])
    asked: list[str] = []

    def unavailable(name: str) -> str | None:
        asked.append(name)
        return "frozen" if how == "no child" else None

    monkeypatch.setattr(kernel_child, "decoder_child_unavailable_reason", unavailable)
    starts = []
    error = (
        DecoderChildStartError
        if how == "start fails"
        else decoder_child.DecoderChildImportError
    )

    def refuse(*args: object, **kwargs: object) -> NoReturn:
        starts.append(args)
        raise error("cannot start the decoder process: no")

    monkeypatch.setattr(kernel_child, "DecoderChild", refuse)
    with caplog.at_level(logging.DEBUG, logger="archivey"):
        for _ in range(3):
            assert kernels.lzw(frozenset(), isolated=True) is None
    assert len(asked) == 1
    assert len(starts) == (0 if how == "no child" else 1)
    logged = "cannot be imported" if how == "import fails" else "cannot run in a"
    assert sum(logged in r.message for r in caplog.records) == 1
    assert deps.archivey_speedups.child_import_failed is (how == "import fails")
    assert _FakeLzw.built == 0


@needs_speedups
def test_the_packages_errors_have_the_module_the_child_matches() -> None:
    """The child's errors are rebuilt by their module and name
    (``kernel_child._ERRORS``): PyO3 sets that module to ``_speedups``."""
    import archivey_speedups

    for name in (
        "CodecError",
        "CorruptDataError",
        "TruncatedDataError",
        "UnsupportedDataError",
    ):
        kind = getattr(archivey_speedups, name)
        assert (kind.__module__, kind.__qualname__) in kernel_child._ERRORS


@requires("archivey_package_formats")
@needs_speedups
def test_cab_members_open_at_once_give_their_children_back(
    child_builds: list[str],
) -> None:
    """Two LZX folders' members open together both park when they close: the one
    replaced gives back its decoder child at once (the leak oracle checks)."""
    text = b"".join(b"line %d\n" % i for i in range(9000))
    folders = [
        CabFolder("lzx", 15, LzxEncoder(window_bits=15)),
        CabFolder("lzx", 15, LzxEncoder(window_bits=15)),
    ]
    raw = write_cab(
        [CabFile("a", text, folder=0), CabFile("b", text, folder=1)], folders
    )
    config = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
    gc_was = gc.isenabled()
    gc.disable()
    try:
        with open_archive(
            io.BytesIO(raw), config=config, concurrent_operations=True
        ) as reader:
            first, second = reader.open("a"), reader.open("b")
            assert first.read() == second.read() == text
            first.close()
            second.close()
            leased = [
                child
                for child in gc.get_objects()
                if isinstance(child, decoder_child.DecoderChild)
                and child._lease.process is not None
            ]
            assert len(leased) == 1  # the parked one, given back at close
    finally:
        if gc_was:
            gc.enable()
    assert child_builds.count("lzx.Decompressor") == 2


_SMALL_BLOCKS = {
    "adc": (b"\x80A", b"A"),
    "lzfse": (b"bvx$", b""),
    "lzo1x": (b"\x11\x00\x00", b""),
    "lzvn": (b"\x06" + bytes(7), b""),
    "snappy": (b"\x01\x00A", b"A"),
}


@pytest.fixture
def children(monkeypatch: pytest.MonkeyPatch) -> list[DecoderChild]:
    """The decoder children taken for a kernel."""
    taken: list[DecoderChild] = []
    start = kernel_child._start

    def spy(**kwargs: bool) -> DecoderChild:
        taken.append(start(**kwargs))
        return taken[-1]

    monkeypatch.setattr(kernel_child, "_start", spy)
    return taken


@needs_speedups
@pytest.mark.parametrize("name", sorted(_SMALL_BLOCKS))
def test_a_block_kernel_keeps_one_child_for_its_blocks(
    name: Any, children: list[DecoderChild]
) -> None:
    """The data decides how many blocks there are, so the number of children must not
    follow it. The lease gives the child back; a call after that keeps none."""
    block, plain = _SMALL_BLOCKS[name]
    lease = kernels.KernelLease()
    decompress: Any = kernels.for_plugin(name, frozenset(), isolated=True, lease=lease)
    for _ in range(200):
        assert decompress(block, max_size=64) == plain
    assert len(children) == 1
    assert children[0].takes_requests()
    lease.release()
    assert not children[0].takes_requests()
    assert decompress(block, max_size=64) == plain
    assert len(children) == 2
    assert not children[1].takes_requests()


@needs_speedups
def test_a_block_kernel_runs_no_earlier_block_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that served an earlier decoder is replaced when a call fails, and a
    stateful decoder's calls are run again in the new one. No block needs another, so
    a clean stream costs one request a block, however long, and only a refused block
    runs twice."""
    plain = random.Random(3).randbytes(1 << 16)
    block = b"\x80\x80\x04\xf4\xff\xff" + plain
    lease = kernels.KernelLease()
    decompress: Any = kernels.for_plugin(
        "snappy", frozenset(), isolated=True, lease=lease
    )
    # Leaves a child in the pool that has served.
    assert decompress(block, max_size=1 << 16) == plain
    lease.release()

    requests: list[int] = []
    fresh: list[bool] = []
    exchange, take = DecoderChild._exchange, decoder_child.POOL.take

    def spy_exchange(self: DecoderChild, tag: int, *args: Any) -> Any:
        if tag == decoder_child.CALL:
            requests.append(tag)
        return exchange(self, tag, *args)

    def spy_take(**kwargs: bool) -> Any:
        fresh.append(kwargs.get("fresh", False))
        return take(**kwargs)

    monkeypatch.setattr(DecoderChild, "_exchange", spy_exchange)
    monkeypatch.setattr(decoder_child.POOL, "take", spy_take)
    decompress = kernels.for_plugin("snappy", frozenset(), isolated=True, lease=lease)
    blocks = 2 * decoder_child.REPLAY_LIMIT // len(block)
    for _ in range(blocks):
        assert decompress(block, max_size=1 << 16) == plain
    assert (len(requests), fresh) == (blocks, [False])
    with pytest.raises(CorruptionError):
        decompress(block[:-1], max_size=1 << 16)
    assert (len(requests), fresh) == (blocks + 2, [False, True])
    lease.release()


@needs_speedups
def test_a_block_kernel_drops_the_child_of_a_failed_block(
    children: list[DecoderChild],
) -> None:
    block, plain = _SMALL_BLOCKS["snappy"]
    lease = kernels.KernelLease()
    decompress: Any = kernels.for_plugin(
        "snappy", frozenset(), isolated=True, lease=lease
    )
    assert decompress(block, max_size=64) == plain
    with pytest.raises(CorruptionError, match="ends inside a literal"):
        decompress(b"\x02\x04A", max_size=64)
    assert not children[0].takes_requests()
    assert decompress(block, max_size=64) == plain
    assert len(children) == 2
    lease.release()


@needs_speedups
def test_blocks_decoded_at_once_have_a_child_each(children: list[DecoderChild]) -> None:
    """Two threads never share a child, and the lease gives back every one."""
    lease = kernels.KernelLease()
    decompress: Any = kernels.for_plugin(
        "snappy", frozenset(), isolated=True, lease=lease
    )
    blocks = [(bytes([1, 0, i]), bytes([i])) for i in range(200)]
    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(lambda b: decompress(b[0], max_size=64), blocks))
    assert got == [plain for _, plain in blocks]
    assert 1 <= len(children) <= 4
    lease.release()
    assert not any(child.takes_requests() for child in children)


@needs_speedups
def test_a_forked_block_kernel_takes_its_own_child(
    children: list[DecoderChild], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process made by ``fork`` must not use the child it inherited."""
    block, plain = _SMALL_BLOCKS["snappy"]
    lease = kernels.KernelLease()
    decompress: Any = kernels.for_plugin(
        "snappy", frozenset(), isolated=True, lease=lease
    )
    assert decompress(block, max_size=64) == plain
    process = children[0]._lease.process
    assert process is not None
    monkeypatch.setattr(process, "pid", -1)
    assert decompress(block, max_size=64) == plain
    assert len(children) == 2
    lease.release()
    monkeypatch.undo()
    process.end()


def test_an_excluded_package_starts_no_child(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, lzw=1)
    monkeypatch.setattr(kernel_child, "_table", [])

    def refuse(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("a child was started")

    monkeypatch.setattr(kernel_child, "DecoderChild", refuse)
    assert kernels.lzw(EXCLUDED, isolated=True) is None
    assert kernel_child.open_kernels(EXCLUDED) is None


@needs_speedups
def test_an_old_kernel_in_the_child_is_not_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(kernel_child, "_table", [{"lzw": 0, "lzx": 2}])
    monkeypatch.setattr(_select, "_too_old_logged", set())
    assert kernels.lzw(frozenset(), isolated=True) is None
    assert _lzx(frozenset(), isolated=True) is not None


def test_a_plugin_lookup_without_the_package_loads_no_python_decoder() -> None:
    """``for_plugin`` answers ``None`` without loading a Python twin: the twins of
    ``crc16_arc``, ``lzw`` and ``lzh`` leave core with their formats, as ``lzx``'s did,
    so core must not import them to learn that the package is off. (Today core still
    imports every reader at start-up, so the test counts what the lookups add.)"""
    script = """
import sys
from typing import get_args
from archivey.internal import kernels
from archivey.speedups import SpeedupName
from archivey.types import OptionalLibrary

off = frozenset({OptionalLibrary.ARCHIVEY_SPEEDUPS})
before = set(sys.modules)
for name in get_args(SpeedupName):
    for isolated in (False, True):
        got = kernels.for_plugin(name, off, isolated=isolated, lease=kernels.KernelLease())
        assert got is None, (name, got)
print(sorted(set(sys.modules) - before))
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]", result.stdout
