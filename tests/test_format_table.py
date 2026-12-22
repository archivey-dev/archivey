"""Core's format table repeats, as data, what each handler declares (plugin-platform
step 1.1): the registry is to read the entries without importing the reader modules,
so an entry that drifts from its handler would detect a format the reader does not
match. This test holds every entry to its handler."""

from __future__ import annotations

import pytest

from archivey.formats import FormatHandler, SequentialFormatHandler
from archivey.internal.format_table import (
    CORE_CODECS,
    CORE_FORMATS,
    CodecEntry,
    HandlerEntry,
    handler_entry,
    load,
)
from archivey.internal.streams.codecs.base import Codec
from archivey.types import ArchiveFormat, CompressionAlgorithm

_ENTRIES = [e for e in CORE_FORMATS if isinstance(e, HandlerEntry)]


@pytest.mark.parametrize("entry", _ENTRIES, ids=lambda e: e.handler.rpartition(":")[2])
def test_an_entry_says_what_its_handler_declares(entry: HandlerEntry) -> None:
    handler = load(entry.handler)
    assert isinstance(handler, type) and issubclass(handler, FormatHandler)
    assert entry.format == handler.format
    assert entry.extensions == tuple(handler.extensions)
    assert entry.magic == tuple((m.offset, m.data) for m in handler.magic)
    probe = None if entry.probe is None else load(entry.probe)
    assert probe is handler.probe
    assert entry.supports_password is handler.supports_password
    assert entry.requires == tuple(handler.requires)
    assert entry.install_hint == handler.install_hint
    assert entry.sequential is issubclass(handler, SequentialFormatHandler)
    assert entry.uses_encoding is bool(handler.uses_encoding)
    reason = getattr(handler, "non_seekable_reason", None)
    assert entry.non_seekable_reason == (None if entry.sequential else reason)


def test_each_format_has_one_entry() -> None:
    formats = [e.format for e in _ENTRIES]
    assert len(formats) == len(set(formats))
    for entry in _ENTRIES:
        assert handler_entry(entry.format) is entry
    assert handler_entry(ArchiveFormat.ZIP) is None


def test_a_named_check_is_importable() -> None:
    for entry in _ENTRIES:
        refinement_checks = tuple(check for _, check in entry.refines)
        for path in (
            entry.before_open,
            entry.stub_validator,
            entry.probe,
            *refinement_checks,
        ):
            if path is not None:
                assert callable(load(path))


def test_a_lazy_check_names_the_function_it_stands_for() -> None:
    from archivey.internal.format_adapter import _lazy

    path = "archivey.internal.backends.cpio_reader:_binary_probe"
    wrapper = _lazy(path)
    assert path in repr(wrapper)


def test_every_core_codec_has_one_entry_in_its_order() -> None:
    from archivey.internal.streams.codecs.registry import stream_codecs

    assert [e.codec for e in CORE_CODECS] == [c.codec for c in stream_codecs()]


@pytest.mark.parametrize("entry", CORE_CODECS, ids=lambda e: e.codec.name)
def test_a_codec_entry_says_what_its_codec_declares(entry: CodecEntry) -> None:
    from archivey.internal.streams.codecs.registry import stream_codec

    codec = stream_codec(entry.codec)
    assert entry.stream == codec.stream_format
    assert entry.extensions == codec.extension_aliases
    assert entry.magic == tuple((m.offset, m.magic) for m in codec.magic)
    assert all(m.format == codec.single_file_format for m in codec.magic)


def test_the_policy_s_tables_agree_with_the_codec_entries() -> None:
    """What step 2 reads from the entries in place of the policy's own tables: the
    method each whole-file compression runs, and the methods a method's data runs
    too."""
    from archivey.format_policy import _DECODES_WITH, _STREAM_METHODS

    # The policy has no stream method for an uncompressed file (STORED), and the
    # encodings (uu, base64) compress nothing (``method=None``).
    streams = {
        e.stream: e.method
        for e in CORE_CODECS
        if e.stream is not None and e.method not in (None, CompressionAlgorithm.STORED)
    }
    assert streams == _STREAM_METHODS
    for entry in CORE_CODECS:
        if entry.method is None:
            continue
        expected = (entry.method, *entry.also_decodes)
        assert _DECODES_WITH.get(entry.method, (entry.method,)) == expected
    # Every row the other way too. LZFSE is a DMG block codec, not a stream codec: its
    # row (LZFSE data may hold LZVN blocks) moves with the DMG entry, not with these.
    ran = {e.method for e in CORE_CODECS if e.method is not None}
    assert set(_DECODES_WITH) - ran == {CompressionAlgorithm.LZFSE}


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
    pairs.add((CompressionAlgorithm.LZ4, Codec.LZ4_BLOCK))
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
