"""``CodecHandler.stored_metadata``: what a single-file format stores about the file it
compressed (its name, time, mode and size), read from the file's first bytes and
handed to archivey as a :class:`~archivey.formats.StoredMetadata` record, which archivey
puts on the member (plugin platform ruling R28).

The member's name stays the one archivey gives every single file, from the source's
own name; the stored name goes to ``raw_name`` and, decoded, to the extra key the
record names. lzop and mozlz4 are the first codecs to use it."""

from __future__ import annotations

import datetime
from collections.abc import Iterator
from pathlib import Path
from typing import ClassVar

import pytest

from archivey import ArchiveMember, CorruptionError, open_archive
from archivey.formats import CodecCall, PluginStream, StoredMetadata, register_codec
from archivey.internal.format_adapter import registration_scope
from archivey.internal.streams.codecs.base import Codec, MetadataContext
from archivey.internal.streams.codecs.core_handler import core_handler_codec
from archivey.types import MemberType, StreamFormat
from tests.test_codec_api import ToyDecompressor, ToyError, ToyHandler, toy_compress

_TEXT = b"stored metadata\n" * 50
_WHEN = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.UTC)


class _MetaStream(PluginStream):
    TOYM = "toym"


class _MetaHandler(ToyHandler):
    """TOY streams whose first record is described by a fixed record."""

    stream_format = _MetaStream.TOYM
    extension_aliases = ()
    metadata_head = 6
    record: ClassVar[StoredMetadata | None] = None
    heads: ClassVar[list[bytes]] = []

    def decompressor(self, call: CodecCall) -> ToyDecompressor:
        return ToyDecompressor()

    def stored_metadata(self, head: bytes) -> StoredMetadata | None:
        type(self).heads.append(head)
        mark = head[5:6]
        if mark == b"!":
            raise CorruptionError("a damaged header is left to the read")
        if mark == b"?":
            raise ToyError("a damaged header, in the library's own error")
        if mark == b"~":
            raise KeyError("a bug in the hook")
        return type(self).record


@pytest.fixture(autouse=True)
def _registered() -> Iterator[None]:
    _MetaHandler.heads.clear()
    _MetaHandler.record = None
    with registration_scope():
        register_codec(_MetaHandler)
        yield


def _member(tmp_path: Path, data: bytes = _TEXT) -> ArchiveMember:
    path = tmp_path / "notes.txt.toym"
    path.write_bytes(toy_compress(data))
    with open_archive(path) as reader:
        (member,) = reader.members()
        return member


def test_the_record_fills_the_member(tmp_path: Path) -> None:
    _MetaHandler.record = StoredMetadata(
        name="café.txt".encode(),
        name_key="toym.original_filename",
        modified=_WHEN,
        mode=0o640,
        size=len(_TEXT),
        extra={"toym.level": 3},
    )
    member = _member(tmp_path)
    assert _MetaHandler.heads == [toy_compress(_TEXT)[:6]]
    assert member.name == "notes.txt"
    assert member.raw_name == "café.txt".encode()
    assert member.extra["toym.original_filename"] == "café.txt"
    assert member.extra["toym.level"] == 3
    assert member.modified == _WHEN
    assert member.mode == 0o640
    assert member.size == len(_TEXT)


def test_a_name_that_is_not_utf8_keeps_its_bytes_as_surrogates(
    tmp_path: Path,
) -> None:
    _MetaHandler.record = StoredMetadata(
        name=b"caf\xe9", name_key="toym.original_filename"
    )
    assert _member(tmp_path).extra["toym.original_filename"] == "caf\udce9"


def test_a_declared_encoding_decodes_the_name(tmp_path: Path) -> None:
    _MetaHandler.record = StoredMetadata(
        name=b"caf\xe9", name_encoding="latin-1", name_key="toym.original_filename"
    )
    assert _member(tmp_path).extra["toym.original_filename"] == "café"


@pytest.mark.parametrize(
    ("name", "encoding"),
    [
        (b"abc", "utf-16-le"),
        (b"\x00\xd8", "utf-16-le"),
        (b" \x82<\xfd\xe6", "punycode"),
    ],
    ids=["odd-length", "lone-surrogate", "punycode"],
)
def test_a_name_its_encoding_cannot_decode_adds_nothing(
    tmp_path: Path, name: bytes, encoding: str
) -> None:
    """A stored name its declared encoding cannot decode is a damaged header: the
    record adds nothing, as when the hook raises, and the open goes on."""
    _MetaHandler.record = StoredMetadata(
        name=name,
        name_encoding=encoding,
        name_key="toym.original_filename",
        size=7,
    )
    member = _member(tmp_path)
    assert member.raw_name is None
    assert "toym.original_filename" not in member.extra
    assert member.size != 7


def test_no_record_leaves_the_member_as_it_was(tmp_path: Path) -> None:
    member = _member(tmp_path)
    assert member.raw_name is None
    assert member.modified is None


_A_RECORD = StoredMetadata(name=b"x", name_key="toym.original_filename")


@pytest.mark.parametrize("mark", [b"!", b"?"], ids=["archivey-error", "translated"])
def test_a_damaged_header_adds_nothing(tmp_path: Path, mark: bytes) -> None:
    """An ``ArchiveyError`` from the hook, or an error its ``translate_exception``
    maps, stops the record and leaves the open alone."""
    _MetaHandler.record = _A_RECORD
    member = _member(tmp_path, mark * 4 + _TEXT)  # the first record's 2nd byte
    assert member.raw_name is None


def test_an_untranslated_error_from_the_hook_propagates(tmp_path: Path) -> None:
    """An error no translation maps is a bug in the hook, as for the decoder."""
    _MetaHandler.record = _A_RECORD
    with pytest.raises(KeyError, match="a bug in the hook"):
        _member(tmp_path, b"~" * 4 + _TEXT)


def test_an_error_reading_the_header_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the hook's own errors say the header is damaged: a failure to read the
    source is the source's, and the hook is not asked."""
    from archivey.internal.backends import single_file_reader

    def failing(self: object, length: int) -> bytes:
        raise CorruptionError("the source failed")

    monkeypatch.setattr(single_file_reader.SingleFileReader, "_peek_header", failing)
    _MetaHandler.record = _A_RECORD
    with pytest.raises(CorruptionError, match="the source failed"):
        _member(tmp_path)
    assert _MetaHandler.heads == []


def test_a_name_needs_its_key() -> None:
    with pytest.raises(ValueError, match="name_key"):
        StoredMetadata(name=b"x")


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        ({"name": b"x", "name_key": "k", "name_encoding": "nope"}, "encoding"),
        ({"name": b"x", "name_key": "k", "name_encoding": "rot13"}, "encoding"),
        ({"size": -1}, "size"),
        ({"mode": 0o100644}, "mode"),
        ({"mode": -1}, "mode"),
        ({"mode": 2**32}, "mode"),
        ({"name": b"x", "name_key": "k", "extra": {"k": 1}}, "name_key"),
        ({"size": 3.5}, "size"),
        ({"size": True}, "size"),
        ({"mode": 12.5}, "mode"),
        ({"modified": "yesterday"}, "modified"),
        ({"name": "x", "name_key": "k"}, "name"),
        ({"name": b"x", "name_key": 1}, "name_key"),
        ({"name": b"x", "name_key": "k", "name_encoding": 8}, "encoding"),
        ({"extra": [("k", 1)]}, "extra"),
    ],
    ids=[
        "encoding",
        "not-a-text-encoding",
        "size",
        "file-type-bits",
        "negative-mode",
        "huge-mode",
        "key-in-extra",
        "float-size",
        "bool-size",
        "float-mode",
        "text-modified",
        "text-name",
        "int-name-key",
        "int-encoding",
        "list-extra",
    ],
)
def test_a_record_refuses_values_a_member_cannot_hold(
    fields: dict[str, object], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        StoredMetadata(**fields)  # type: ignore[arg-type]  # values vary by case


def test_a_core_table_entry_applies_its_handlers_record() -> None:
    """Core's own handler-based codecs (``core_handler``) fill the member from the
    record too: the path lzop and mozlz4 take once ported."""

    class _CoreMeta(_MetaHandler):
        pass

    _MetaHandler.record = StoredMetadata(size=7, mode=0o600)
    entry = core_handler_codec(
        f"{__name__}:_CoreMeta",
        codec=Codec.MOZLZ4,
        stream_format=StreamFormat.MOZLZ4,
        magic=(b"TOYM",),
        concatenated=False,
        restart_points=False,
        holds_back_errors=False,
    )
    entry._handler = _CoreMeta()
    data = toy_compress(_TEXT)
    ctx = MetadataContext(
        peek_header=lambda n: data[:n],
        probe_decompressed_size=lambda: None,
        probe_lzip_index=lambda: None,
        peek_trailer=lambda n: None,
    )
    member = ArchiveMember(type=MemberType.FILE, name="x")
    entry.extract_metadata(ctx, member)
    assert (member.size, member.mode) == (7, 0o600)
