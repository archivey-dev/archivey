"""Core's tables of formats and codecs say, as data, what each reader and codec
declares, so that the registry reads them without importing the readers. An entry that
drifts from its reader would detect a format the reader does not match.
``tests/test_format_packages.py`` holds the hints to the packages' manifests."""

from __future__ import annotations

import pytest

from archivey.internal.base_reader import ReadBackend
from archivey.internal.format_table import (
    CORE_CODECS,
    CORE_FORMATS,
    HINTED_FORMATS,
    CodecEntry,
    container_speedup_codecs,
    decodes_with,
    handler_entry,
    load,
    packaged_methods,
    stream_methods,
)
from archivey.internal.open_names import core_names
from archivey.internal.registry import get_registry
from archivey.internal.streams.codecs.base import Codec
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    ContainerFormat,
    StreamFormat,
)


def test_each_format_has_one_entry() -> None:
    formats = [e.format for e in HINTED_FORMATS]
    assert len(formats) == len(set(formats))
    for entry in HINTED_FORMATS:
        assert handler_entry(entry.format) is entry
    assert handler_entry(ArchiveFormat.ZIP) is None


def test_a_named_check_is_importable() -> None:
    checks = [
        path
        for entry in HINTED_FORMATS
        for path in (
            entry.refused_for_replacement,
            entry.stub_validator,
            entry.header_check,
            entry.probe,
        )
        if path is not None
    ]
    assert checks
    for path in checks:
        assert isinstance(path, str)
        assert callable(load(path))


def test_a_lazy_check_names_the_function_it_stands_for() -> None:
    from archivey.internal.plugin_registration import _lazy

    path = "archivey.internal.hint_checks:binary_cpio"
    wrapper = _lazy(path)
    assert path in repr(wrapper)


def test_every_core_codec_has_one_entry_in_its_order() -> None:
    from archivey.internal.streams.codecs.registry import stream_codecs

    get_registry()
    assert [e.codec for e in CORE_CODECS] == [c.codec for c in stream_codecs()]


@pytest.mark.parametrize("entry", CORE_CODECS, ids=lambda e: e.codec.name)
def test_a_codec_entry_says_what_its_codec_declares(entry: CodecEntry) -> None:
    from archivey.internal.streams.codecs.registry import stream_codec

    get_registry()  # a codec that a package decodes has its place from then on
    codec = stream_codec(entry.codec)
    assert entry.stream == codec.stream_format
    assert entry.extensions == codec.extension_aliases
    assert entry.magic == tuple((m.offset, m.magic) for m in codec.magic)
    assert all(m.format == codec.single_file_format for m in codec.magic)


def test_the_method_each_whole_file_compression_runs() -> None:
    """What ``FormatPolicy(exclude=)`` and a single-file member's ``compression`` read
    from the codec entries. Nothing for an uncompressed file, uuencode or base64."""
    m, s = CompressionAlgorithm, StreamFormat
    assert stream_methods() == {
        s.GZIP: m.DEFLATE,
        s.ZLIB: m.DEFLATE,
        s.BZIP2: m.BZIP2,
        s.XZ: m.XZ,
        s.LZMA_ALONE: m.LZMA,
        s.LZIP: m.LZMA,
        s.ZSTD: m.ZSTD,
        s("lz4"): m("lz4"),
        s("mozlz4"): m("lz4"),
        s("br"): m("brotli"),
        s("lzo"): m("lzo"),
        s("Z"): m("lzw"),
        s("bz3"): m("bzip3"),
        s("sz"): m("snappy"),
        s("pbzx"): m.XZ,
    }


def test_the_methods_a_method_s_data_runs_too() -> None:
    """xz data is LZMA2 inside, and an LZFSE stream (decoded by the DMG reader) may hold
    LZVN blocks. Every other method runs only itself."""
    m = CompressionAlgorithm
    expected = {m.XZ: (m.XZ, m.LZMA2), m("lzfse"): (m("lzfse"), m("lzvn"))}
    methods = {*core_names(m), *packaged_methods()}
    assert methods >= expected.keys()
    for method in methods:
        assert decodes_with(method) == expected.get(method, (method,))
    # Entries that share a method (xz and pbzx) say the same.
    for entry in CORE_CODECS:
        if entry.method is not None:
            assert decodes_with(entry.method) == (entry.method, *entry.also_decodes)


def test_the_codecs_with_a_speed_up_each_container_s_reader_uses() -> None:
    """What ``FormatAvailability.faster_with`` asks about, beyond the outer stream."""
    c = ContainerFormat
    expected = {
        c.SEVEN_Z: (Codec.DEFLATE, Codec.BZIP2),
        c.ZIP: (Codec.DEFLATE, Codec.BZIP2),
        c("squashfs"): (Codec.LZO,),
    }
    for container in core_names(c):
        assert container_speedup_codecs(container) == expected.get(container, ())
    # Formats that a package of archivey's reads: the hint table has them.
    hinted = {
        "deb": (Codec.GZIP, Codec.BZIP2),
        "rpm": (Codec.GZIP, Codec.BZIP2),
        "makeself": (Codec.GZIP, Codec.BZIP2, Codec.LZOP),
        "xar": (Codec.ZLIB, Codec.BZIP2),
        "pkg": (Codec.ZLIB, Codec.BZIP2, Codec.GZIP),
    }
    for name, codecs in hinted.items():
        assert container_speedup_codecs(c(name)) == codecs


def test_a_module_entry_s_format_is_the_one_its_backend_reads() -> None:
    for entry in CORE_FORMATS:
        if entry.format is None:
            # Without a format, the lookups by container skip the entry.
            assert not entry.replaceable
            assert not entry.speedup_codecs and not entry.optional_codecs
            continue
        backend = load(entry.backend)
        assert isinstance(backend, type) and issubclass(backend, ReadBackend)
        assert tuple(backend.FORMATS) == (entry.format,)


def _method_codec_pairs() -> set[tuple[CompressionAlgorithm, Codec]]:
    """Every (method, codec) pair core's readers already state: ZIP's method table,
    7z's, the codecs a reader asks for by method (``ReaderContext.decompress``) and
    the LZ4 block decoder those calls use for a block."""
    from archivey.internal.backends.sevenzip.methods import _METHODS
    from archivey.internal.backends.zip.methods import (
        _ZIP_COMPRESSION_ALGOS,
        _ZIP_METHOD_CODECS,
    )
    from archivey.internal.format_adapter import _PLUGIN_CODECS

    pairs = {
        (_ZIP_COMPRESSION_ALGOS[i], codec)
        for i, codec in _ZIP_METHOD_CODECS.items()
        if i in _ZIP_COMPRESSION_ALGOS
    }
    pairs |= {(m.algorithm, m.codec) for m in _METHODS if m.codec is not None}
    pairs |= set(_PLUGIN_CODECS.items())
    pairs.add((CompressionAlgorithm("lz4"), Codec.LZ4_BLOCK))
    return pairs


def test_a_codec_entry_runs_the_method_core_s_readers_name_it_for() -> None:
    """The method on every entry, those with no stream facet too, is the one ZIP's and
    7z's method tables and the readers' calls by method pair with its codec."""
    by_codec = {e.codec: e for e in CORE_CODECS}
    pairs = _method_codec_pairs()
    checked = set()
    for method, codec in pairs:
        if codec in by_codec:
            assert by_codec[codec].method == method, codec
            checked.add(codec)
    # Every entry that runs a method is named by one of those tables, except the
    # stream codecs only a file format reaches; those the stream test holds.
    unchecked = {
        e.codec for e in CORE_CODECS if e.method is not None and e.stream is None
    } - checked
    assert unchecked == set()
