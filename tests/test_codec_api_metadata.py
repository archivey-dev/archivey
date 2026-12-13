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

from archivey import CorruptionError, open_archive
from archivey.formats import CodecCall, PluginStream, StoredMetadata, register_codec
from archivey.internal.format_adapter import registration_scope
from tests.test_codec_api import ToyDecompressor, ToyHandler, toy_compress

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
        if head[5:6] == b"!":
            raise CorruptionError("a damaged header is left to the read")
        return type(self).record


@pytest.fixture(autouse=True)
def _registered() -> Iterator[None]:
    _MetaHandler.heads.clear()
    _MetaHandler.record = None
    with registration_scope():
        register_codec(_MetaHandler)
        yield


def _member(tmp_path: Path, data: bytes = _TEXT):  # type: ignore[no-untyped-def]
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


def test_no_record_leaves_the_member_as_it_was(tmp_path: Path) -> None:
    member = _member(tmp_path)
    assert member.raw_name is None
    assert member.modified is None


def test_an_archivey_error_from_the_hook_is_left_to_the_read(tmp_path: Path) -> None:
    data = b"!" * 4 + _TEXT  # the first record's 2nd byte is "!"
    member = _member(tmp_path, data)
    assert member.raw_name is None


def test_a_name_needs_its_key() -> None:
    with pytest.raises(ValueError, match="name_key"):
        StoredMetadata(name=b"x")
