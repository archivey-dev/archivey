"""``PluginError``: what a plugin that breaks the plugin interface raises, and which
plugin and package it names."""

from __future__ import annotations

import copy
import io
import pickle
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, cast

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveyError,
    ArchiveyUsageError,
    ContainerFormat,
    CorruptionError,
    MemberType,
    StreamFormat,
    open_archive,
    open_stream,
)
from archivey.cli.main import main
from archivey.exceptions import PluginError
from archivey.formats import (
    BlockStart,
    CodecCall,
    CodecHandler,
    ForwardStream,
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberDigest,
    MemberRecord,
    MemberSpan,
    PasswordConfirmVerdict,
    ReaderContext,
    ReaderSource,
    SequentialFormatHandler,
    SequentialReader,
    register_codec,
    register_format,
)
from archivey.internal.plugin_registration import registration_scope
from tests.streams_util import NonSeekableBytesIO

if TYPE_CHECKING:
    Walk = Callable[["_Reader", ForwardStream], Iterator[Any]]

_FORMAT = ArchiveFormat("toybug")
_CODEC = StreamFormat("toyplain")
_DATA = b"TBUG" + b"payload"


class _Reader(SequentialReader):
    broken: Walk

    def __init__(self, context: ReaderContext) -> None:
        self.context = context

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        return type(self).broken(self, stream)

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        return CorruptionError(f"claimed: {exc}")


def _handler(walk: Walk) -> type[SequentialFormatHandler]:
    class Reader(_Reader):
        broken = walk

    class ToyHandler(SequentialFormatHandler):
        format = _FORMAT
        magic = (Magic(0, b"TBUG"),)

        def open_sequential(self, context: ReaderContext) -> _Reader:
            return Reader(context)

        @classmethod
        def translate_exception(cls, exc: Exception) -> ArchiveyError | None:
            return CorruptionError(f"claimed: {exc}")

    return ToyHandler


class _Plain:
    """Gives its input back, and may report a block that is not a ``BlockStart``."""

    eof = False
    needs_input = True
    unused_data = b""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        del max_length
        return data


class _BadBlocks(_Plain):
    def block_starts(self) -> list[BlockStart]:
        return ["not a block"]  # type: ignore[list-item]


class ToyCodec(CodecHandler):
    stream_format = _CODEC

    def decompressor(self, call: CodecCall) -> Any:
        del call
        return _Plain()

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        return CorruptionError(f"claimed by the codec: {exc}")


class BadBlockCodec(ToyCodec):
    restart_points = True

    def decompressor(self, call: CodecCall) -> Any:
        del call
        return _BadBlocks()


def _yields_none(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    del reader, stream
    yield None


def _yields_no_member(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    del reader, stream
    yield MemberSpan("name")  # type: ignore[arg-type]


def _holds_twice(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    del stream
    member = ArchiveMember(name="a", type=MemberType.FILE)
    reader.context.hold(member)
    reader.context.hold(member)
    yield MemberSpan(member)


def _bad_count(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    del stream
    reader.context.charge_retained_metadata(-1, what="a table")
    yield None


def _reads_handed_off(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    del reader
    stream.decompress(StreamFormat.GZIP)
    stream.read(1)
    yield None


@pytest.mark.parametrize("provider", ["toy-pkg", None])
@pytest.mark.parametrize(
    "walk",
    [_yields_none, _yields_no_member, _holds_twice, _bad_count, _reads_handed_off],
)
def test_a_format_plugins_bug_names_it_and_is_no_archive_error(
    walk: Walk, provider: str | None
) -> None:
    """Every kind of check, in archivey's adapter and in the objects a plugin holds,
    though the handler maps every exception to ``CorruptionError``."""
    with registration_scope():
        register_format(_handler(walk), provider=provider)
        with (
            pytest.raises(PluginError) as raised,
            open_archive(io.BytesIO(_DATA)) as reader,
        ):
            reader.members()
    error = raised.value
    assert not isinstance(error, (ArchiveyError, ArchiveyUsageError))
    assert not isinstance(error, (TypeError, ValueError))
    assert (error.plugin, error.provider) == ("ToyHandler", provider)
    package = f" from {provider}" if provider else ""
    assert str(error) == f"{error.message} (a bug in the plugin ToyHandler{package})"
    again = pickle.loads(pickle.dumps(error))
    assert (str(again), again.provider) == (str(error), provider)


def test_a_codecs_bug_names_the_codec() -> None:
    with registration_scope():
        register_codec(BadBlockCodec, provider="codec-pkg")
        with (
            pytest.raises(PluginError, match="BlockStart") as raised,
            open_stream(io.BytesIO(b"abc"), format=_CODEC, seekable=True) as stream,
        ):
            stream.read()
    assert (raised.value.plugin, raised.value.provider) == (
        "BadBlockCodec",
        "codec-pkg",
    )


@pytest.mark.parametrize("ask", ["speedup", "check_decoder_memory"])
def test_a_codecs_wrong_call_names_the_codec(ask: str) -> None:
    class Asks(ToyCodec):
        def decompressor(self, call: CodecCall) -> Any:
            if ask == "speedup":
                call.speedup("nonesuch")  # type: ignore[call-overload]
            call.check_decoder_memory(-1, what="a table")

    with registration_scope():
        register_codec(Asks)
        with (
            pytest.raises(PluginError) as raised,
            open_stream(io.BytesIO(b"abc"), format=_CODEC) as stream,
        ):
            stream.read()
    assert raised.value.plugin == "Asks"


@pytest.mark.parametrize("returned", [None, object()])
def test_a_decompressor_of_the_wrong_type_names_the_codec(returned: object) -> None:
    class Wrong(ToyCodec):
        def decompressor(self, call: CodecCall) -> Any:
            del call
            return returned

    with registration_scope():
        register_codec(Wrong, provider="codec-pkg")
        with (
            pytest.raises(PluginError, match=r"decompressor\(\) must") as raised,
            open_stream(io.BytesIO(b"abc"), format=_CODEC) as stream,
        ):
            stream.read()
    assert (raised.value.plugin, raised.value.provider) == ("Wrong", "codec-pkg")


@pytest.mark.parametrize("output", [None, "text"])
def test_output_that_is_not_bytes_names_the_codec(output: object) -> None:
    """``None`` read as no output, and ended as a truncated archive."""

    class Decoder(_Plain):
        def decompress(self, data: bytes, max_length: int = -1) -> Any:
            del data, max_length
            return output

    class Wrong(ToyCodec):
        def decompressor(self, call: CodecCall) -> Any:
            del call
            return Decoder()

    with registration_scope():
        register_codec(Wrong, provider="codec-pkg")
        with (
            pytest.raises(PluginError, match="must return bytes") as raised,
            open_stream(io.BytesIO(b"abc"), format=_CODEC) as stream,
        ):
            stream.read()
    assert (raised.value.plugin, raised.value.provider) == ("Wrong", "codec-pkg")


@pytest.mark.parametrize("returned", [{"size": 3}, b"name"])
def test_stored_metadata_of_the_wrong_type_names_the_codec(returned: Any) -> None:
    class Wrong(ToyCodec):
        metadata_head = 3

        def stored_metadata(self, head: bytes) -> Any:
            del head
            return returned

    with registration_scope():
        register_codec(Wrong, provider="codec-pkg")
        with (
            pytest.raises(PluginError, match=r"stored_metadata\(\) must") as raised,
            open_archive(
                io.BytesIO(b"abc"),
                format=ArchiveFormat(ContainerFormat.RAW_STREAM, _CODEC),
            ) as reader,
        ):
            reader.members()
    assert (raised.value.plugin, raised.value.provider) == ("Wrong", "codec-pkg")


@pytest.mark.parametrize("returned", [None, {"comment": "x"}])
def test_archive_info_of_the_wrong_type_names_the_plugin(returned: Any) -> None:
    class Reader(_Reader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            del stream
            return iter(())

        def archive_info(self) -> Any:
            return returned

    class Wrong(_handler(_yields_none)):  # type: ignore[misc]
        def open_sequential(self, context: ReaderContext) -> Any:
            return Reader(context)

    with registration_scope():
        register_format(Wrong, provider="toy-pkg")
        with (
            pytest.raises(PluginError, match=r"archive_info\(\) must") as raised,
            open_archive(io.BytesIO(_DATA)) as reader,
        ):
            _ = reader.info
    assert (raised.value.plugin, raised.value.provider) == ("Wrong", "toy-pkg")


@pytest.mark.parametrize("returned", [None, 5])
@pytest.mark.parametrize("method", ["walk", "iter_members"])
def test_a_listing_that_cannot_be_iterated_names_the_plugin(
    method: str, returned: Any
) -> None:
    class Listing(_RejectingIndexed):
        def iter_members(self) -> Any:
            return returned

    class ToyHandler(IndexedFormatHandler):
        format = _FORMAT
        magic = (Magic(0, b"TBUG"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> Listing:
            del source, context
            return Listing("nowhere")

    with registration_scope():
        register_format(
            _handler(lambda reader, stream: returned)
            if method == "walk"
            else ToyHandler,
            provider="toy-pkg",
        )
        with (
            pytest.raises(PluginError, match=rf"\.{method}\(\) must") as raised,
            open_archive(io.BytesIO(_DATA)) as reader,
        ):
            reader.members()
    assert (raised.value.plugin, raised.value.provider) == ("ToyHandler", "toy-pkg")


def test_a_codecs_bug_inside_a_format_plugin_names_the_codec() -> None:
    def walk(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
        del reader
        stream.read_exact(4)
        stream.decompress(_CODEC).read(3)
        yield None

    with registration_scope():
        register_codec(BadBlockCodec, provider="codec-pkg")
        register_format(_handler(walk), provider="toy-pkg")
        with (
            pytest.raises(PluginError, match="BlockStart") as raised,
            open_archive(io.BytesIO(_DATA)) as reader,
        ):
            reader.members()
    assert raised.value.provider == "codec-pkg"


def _bad_unlocked(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    del reader, stream
    member = ArchiveMember(name="a", type=MemberType.DIRECTORY)
    yield MemberSpan(member, unlocked="bogus")  # type: ignore[arg-type]


class _RejectingIndexed(IndexedReader[int]):
    """Gives ``unlocked`` a value archivey does not take, at the step ``at``."""

    def __init__(self, at: str) -> None:
        self.at = at
        self.opened = 0

    def iter_members(self) -> Iterator[MemberRecord[int]]:
        bad: Any = "bogus" if self.at == "iter_members" else None
        yield MemberRecord(ArchiveMember(name="a", type=MemberType.FILE), 0, bad)

    def open_member(self, member: ArchiveMember, locator: int) -> MemberData:
        self.opened += 1
        bad: Any = None
        if self.at == "open_member" or (self.at == "reopen" and self.opened > 1):
            bad = PasswordConfirmVerdict.REJECTED
        return MemberData(cast(BinaryIO, NonSeekableBytesIO(b"xyz")), unlocked=bad)

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        return CorruptionError(f"claimed: {exc}")


@pytest.mark.parametrize("at", ["walk", "iter_members", "open_member", "reopen"])
def test_a_wrong_unlocked_names_the_plugin(at: str) -> None:
    """Checked between two plugin calls, where no translator would name the error."""

    class ToyHandler(IndexedFormatHandler):
        format = _FORMAT
        magic = (Magic(0, b"TBUG"),)

        def open(
            self, source: ReaderSource, context: ReaderContext
        ) -> _RejectingIndexed:
            del source, context
            return _RejectingIndexed(at)

    with registration_scope():
        register_format(
            _handler(_bad_unlocked) if at == "walk" else ToyHandler, provider="toy-pkg"
        )
        with (
            pytest.raises(PluginError, match="gave unlocked=") as raised,
            open_archive(io.BytesIO(_DATA), seekable_members=True) as reader,
        ):
            (member,) = reader.members()
            with reader.open(member) as stream:
                stream.read()
                stream.seek(0)
                stream.read()
    assert (raised.value.plugin, raised.value.provider) == ("ToyHandler", "toy-pkg")


def test_a_format_plugins_bug_under_a_codec_names_the_format() -> None:
    """The codec's translator sees an error its input raised; it is not the codec's."""

    def walk(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
        stream.read_exact(4)
        taken = stream.take(4)
        decoded = reader.context.decompress(taken, _CODEC)
        stream.read(1)  # Moves the walk past what the codec is about to read.
        decoded.read()
        yield None

    with registration_scope():
        register_codec(ToyCodec, provider="codec-pkg")
        register_format(_handler(walk), provider="toy-pkg")
        with (
            pytest.raises(PluginError, match="moved past") as raised,
            open_archive(io.BytesIO(_DATA)) as reader,
        ):
            reader.members()
    assert (raised.value.plugin, raised.value.provider) == ("ToyHandler", "toy-pkg")


def test_the_message_is_escaped() -> None:
    error = PluginError("bad \x1b[2K name")
    assert error.raw_message == "bad \x1b[2K name"
    assert "\x1b" not in str(error)
    assert (error.plugin, error.provider) == (None, None)
    assert str(error) == error.message


@pytest.mark.parametrize(
    "duplicate", [copy.copy, lambda e: pickle.loads(pickle.dumps(e))]
)
def test_a_copy_and_a_pickle_keep_the_message_and_the_names(duplicate: Any) -> None:
    error = PluginError("bad \x1b[2K name")
    error._name("ToyHandler", "toy-pkg")
    again = duplicate(error)
    assert type(again) is PluginError
    assert (again.args, str(again)) == (error.args, str(error))
    assert again.raw_message == error.raw_message
    assert (again.plugin, again.provider) == ("ToyHandler", "toy-pkg")


@pytest.mark.parametrize("command", ["list", "test", "extract"])
def test_the_cli_prints_the_error(tmp_path: Path, command: str) -> None:
    path = tmp_path / "a.toybug"
    path.write_bytes(_DATA)
    args = [command, str(path)]
    if command == "extract":
        args += ["-d", str(tmp_path / "out")]
    err = io.StringIO()
    with registration_scope():
        register_format(_handler(_yields_none), provider="toy-pkg")
        code = main(args, out=io.StringIO(), err=err)
    assert code == 1
    assert "(a bug in the plugin ToyHandler from toy-pkg)" in err.getvalue()
    assert "Traceback" not in err.getvalue()


_HOSTILE = "evil\x1b[2KOK"


def _bad_size(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    stream.read(4)
    member = ArchiveMember(name=_HOSTILE, type=MemberType.FILE, size=5)
    yield MemberSpan(member, data_length=3)


def _bad_length(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    stream.read(4)
    member = ArchiveMember(name=_HOSTILE, type=MemberType.FILE)
    yield MemberSpan(member, data_length=-1)


def _data_and_length(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    stream.read(4)
    member = ArchiveMember(name=_HOSTILE, type=MemberType.FILE)
    yield MemberSpan(member, data=io.BytesIO(b"x"), data_length=3)


def _checked_without_data(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    stream.read(4)
    member = ArchiveMember(name=_HOSTILE, type=MemberType.FILE)
    yield MemberSpan(member, data_length=3, checked=True)


def _same_object_twice(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    stream.read(4)
    member = ArchiveMember(name=_HOSTILE, type=MemberType.FILE)
    yield MemberSpan(member, data_length=3)
    yield MemberSpan(member, data_length=3)


def _refused_digest(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
    stream.read(4)
    member = ArchiveMember(name="a", type=MemberType.FILE)
    yield MemberSpan(member, data_length=3, digests=(MemberDigest(_HOSTILE, b"x"),))


@pytest.mark.parametrize(
    "walk",
    [
        _bad_size,
        _bad_length,
        _data_and_length,
        _checked_without_data,
        _same_object_twice,
        _refused_digest,
    ],
)
def test_a_name_from_the_archive_is_escaped_once(walk: Walk) -> None:
    with registration_scope():
        register_format(_handler(walk))
        with (
            pytest.raises(PluginError) as caught,
            open_archive(io.BytesIO(_DATA), format=_FORMAT) as archive,
        ):
            archive.read(archive.members()[0])
    assert r"evil\x1b[2KOK" in str(caught.value)
    assert r"\\x1b" not in str(caught.value)
    assert _HOSTILE in caught.value.raw_message


@pytest.mark.parametrize("change", ["name", "digests", "checked"])
def test_a_changed_walk_names_the_member_escaped_once(change: str) -> None:
    walks = 0

    def walk(reader: _Reader, stream: ForwardStream) -> Iterator[Any]:
        nonlocal walks
        walks += 1
        again = walks > 1
        stream.read(4)
        name = _HOSTILE + ("2" if again and change == "name" else "")
        digests = (MemberDigest("crc32", b"abcd"),)
        yield MemberSpan(
            ArchiveMember(name=name, type=MemberType.FILE),
            data=io.BytesIO(b"x"),
            digests=digests if again and change == "digests" else (),
            checked=again and change == "checked",
        )

    with registration_scope():
        register_format(_handler(walk))
        with open_archive(io.BytesIO(_DATA), format=_FORMAT) as archive:
            member = archive.members()[0]
            with pytest.raises(PluginError) as caught:
                archive.read(member)
    assert r"evil\x1b[2KOK" in str(caught.value)
    assert r"\\x1b" not in str(caught.value)
