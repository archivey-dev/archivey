"""``ReaderContext.decompress_block``: one block a block format stores whole, decoded
to at most a stated size (plugin-platform task 0.5, the block call)."""

from __future__ import annotations

import io
import zlib
from pathlib import Path

import pytest

from archivey import (
    ArchiveyConfig,
    ArchiveyUsageError,
    CorruptionError,
    FormatPolicy,
    PackageNotInstalledError,
    ResourceLimitError,
    UnsupportedFeatureError,
    open_archive,
)
from archivey.config import DecoderLimits
from archivey.exceptions import PluginError
from archivey.formats import MemberData, register_format
from archivey.internal.plugin_registration import registration_scope
from archivey.types import (
    ArchiveMember,
    CompressionAlgorithm,
    OptionalLibrary,
    StreamFormat,
)
from tests.conftest import requires
from tests.test_format_api import ToyHandler, ToyReader, _compressed_archive
from tests.test_format_api_limits import _context

_PLAIN = b"block of plugin member data " * 40


def _block_plugin(
    method: CompressionAlgorithm | StreamFormat,
    size: int,
    one_stream: bool = False,
) -> type[ToyHandler]:
    """A TOYA plugin whose one member is one block, read whole and decoded with
    ``decompress_block(..., max_size=size)``."""

    class BlockReader(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, _ = locator
            with self._source.view(offset) as view:  # to the end of the file
                raw = view.read()
            decoded = self._context.decompress_block(
                raw, method, max_size=size, one_stream=one_stream
            )
            return MemberData(io.BytesIO(decoded))

    class BlockHandler(ToyHandler):
        def open(self, source, context):  # type: ignore[no-untyped-def]
            return BlockReader(source, context)

    return BlockHandler


def _read(
    tmp_path: Path,
    method: CompressionAlgorithm | StreamFormat,
    stored: bytes,
    size: int,
    config: ArchiveyConfig | None = None,
    *,
    one_stream: bool = False,
) -> bytes:
    with registration_scope():
        register_format(_block_plugin(method, size, one_stream))
        path = _compressed_archive(tmp_path, stored, _PLAIN)
        with open_archive(path, config=config) as reader:
            return reader.read(reader.members()[0])


def test_a_block_decodes_to_at_most_its_size(tmp_path: Path) -> None:
    stored = zlib.compress(_PLAIN)
    assert _read(tmp_path, StreamFormat.ZLIB, stored, len(_PLAIN) + 100) == _PLAIN


def test_a_block_past_its_size_is_damage(tmp_path: Path) -> None:
    stored = zlib.compress(_PLAIN)
    with pytest.raises(CorruptionError, match="decodes to more than 10 bytes"):
        _read(tmp_path, StreamFormat.ZLIB, stored, 10)


def test_one_stream_refuses_bytes_after_the_stream_as_decompress_does(
    tmp_path: Path,
) -> None:
    """``one_stream=True`` means what it means for ``decompress``: bytes after the
    stream's end are damage. Without it they are only reported."""
    stored = zlib.compress(_PLAIN) + b"after"
    assert _read(tmp_path, StreamFormat.ZLIB, stored, len(_PLAIN)) == _PLAIN
    with pytest.raises(CorruptionError):
        _read(tmp_path, StreamFormat.ZLIB, stored, len(_PLAIN), one_stream=True)


def test_one_stream_on_a_format_that_cannot_refuse_names_the_block_call(
    tmp_path: Path,
) -> None:
    """A stream format whose decoder cannot refuse bytes after its end is refused with
    ``one_stream=True``, as ``decompress`` refuses it, in a message naming this call."""
    with pytest.raises(UnsupportedFeatureError, match=r"decompress_block\(one_stream"):
        _read(tmp_path, StreamFormat.GZIP, b"", 10, one_stream=True)


def test_a_block_whose_stream_stops_early_is_damage_not_truncation(
    tmp_path: Path,
) -> None:
    stored = zlib.compress(_PLAIN)[:-8]
    with pytest.raises(CorruptionError) as caught:
        _read(tmp_path, StreamFormat.ZLIB, stored, len(_PLAIN))
    assert type(caught.value) is CorruptionError


@pytest.mark.parametrize(
    "method",
    [StreamFormat.ZLIB, CompressionAlgorithm.DEFLATE, CompressionAlgorithm("lz4")],
)
def test_a_size_over_max_decoder_memory_is_refused_before_the_decode(
    tmp_path: Path, method: CompressionAlgorithm | StreamFormat
) -> None:
    """The block is held whole, so a ``size`` past ``max_decoder_memory`` is refused
    for every method, not only those whose codec takes the size: a zlib bomb with a
    huge stated size does not decode."""
    bomb = zlib.compress(bytes(4 << 20))
    limits = DecoderLimits(max_decoder_memory=1 << 20)
    with pytest.raises(ResourceLimitError, match="decoded block size"):
        _read(tmp_path, method, bomb, 1 << 40, ArchiveyConfig(decoder_limits=limits))


@pytest.mark.parametrize(
    "method", [CompressionAlgorithm.LZMA, CompressionAlgorithm.LZMA2]
)
def test_raw_lzma_needs_properties_so_the_block_call_refuses_it(
    tmp_path: Path, method: CompressionAlgorithm
) -> None:
    with pytest.raises(PluginError, match="needs properties"):
        _read(tmp_path, method, b"\0" * 16, 100)


@requires("archivey_compressors")
def test_lz4_in_a_block_call_is_one_raw_block(tmp_path: Path) -> None:
    block = pytest.importorskip("lz4.block")
    stored = block.compress(_PLAIN, store_size=False)
    assert _read(tmp_path, CompressionAlgorithm("lz4"), stored, 4096) == _PLAIN
    # A block that decodes to more than its size: ``lz4.block`` refuses it.
    with pytest.raises(CorruptionError, match="LZ4 block"):
        _read(tmp_path, CompressionAlgorithm("lz4"), stored, 100)


@requires("archivey_compressors")
def test_a_raw_lz4_block_under_a_cap_past_a_c_int_decodes(tmp_path: Path) -> None:
    """``lz4.block`` takes its buffer size as a C ``int``: a cap of 2 GiB, which the
    default ``max_decoder_memory`` allows, still decodes a small block, and the
    buffer asked for is bounded by what the block can decode to."""
    block = pytest.importorskip("lz4.block")
    stored = block.compress(_PLAIN, store_size=False)
    assert _read(tmp_path, CompressionAlgorithm("lz4"), stored, 2**31) == _PLAIN


def test_a_registered_stream_codec_decodes_in_a_block_call(tmp_path: Path) -> None:
    """A codec added with ``register_codec`` is a method the block call takes, as
    ``decompress`` takes it."""
    from archivey.formats import register_codec
    from tests.test_codec_api import ToyHandler as ToyCodec, toy_compress

    with registration_scope():
        register_codec(ToyCodec)
        stored = toy_compress(_PLAIN)
        assert _read(tmp_path, StreamFormat("toy"), stored, len(_PLAIN)) == _PLAIN


def test_lz4_turned_off_by_the_policy_is_not_installed(tmp_path: Path) -> None:
    block = pytest.importorskip("lz4.block")
    stored = block.compress(_PLAIN, store_size=False)
    config = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"lz4"}))
    with pytest.raises(PackageNotInstalledError):
        _read(tmp_path, CompressionAlgorithm("lz4"), stored, 4096, config)


def test_a_method_the_policy_excludes_is_refused(tmp_path: Path) -> None:
    block = pytest.importorskip("lz4.block")
    stored = block.compress(_PLAIN, store_size=False)
    config = ArchiveyConfig(formats=FormatPolicy(exclude={CompressionAlgorithm("lz4")}))
    with pytest.raises(UnsupportedFeatureError):
        _read(tmp_path, CompressionAlgorithm("lz4"), stored, 4096, config)


@pytest.mark.parametrize("size", [-1, True, 1.5])
def test_a_size_must_be_an_int_of_0_or_more(size: object) -> None:
    context = _context()
    with pytest.raises(PluginError, match="max_size of 0 or more"):
        context.decompress_block(b"", CompressionAlgorithm.STORED, max_size=size)  # type: ignore[arg-type]


def test_a_context_archivey_did_not_build_refuses_the_call() -> None:
    context = _context()
    with pytest.raises(ArchiveyUsageError, match="archivey opened"):
        context.decompress_block(b"", CompressionAlgorithm.STORED, max_size=0)


# --- check_compression_allowed ----------------------------------------------------------
# A context archivey built asks the library too (SquashFS's open-time tests in
# test_squashfs.py); a hand-built one asks the policy only.


def test_a_method_the_policy_excludes_is_not_allowed() -> None:
    config = ArchiveyConfig(formats=FormatPolicy(exclude={CompressionAlgorithm("lz4")}))
    with pytest.raises(UnsupportedFeatureError):
        _context(config).check_compression_allowed(CompressionAlgorithm("lz4"))


def test_a_hand_built_context_asks_the_policy_only() -> None:
    config = ArchiveyConfig(
        formats=FormatPolicy(exclude_libraries={OptionalLibrary.LZ4})
    )
    _context(config).check_compression_allowed(CompressionAlgorithm("lz4"))
    _context().check_compression_allowed(CompressionAlgorithm("lz4"))
