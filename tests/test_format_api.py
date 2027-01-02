"""The plugin API (``archivey.formats``): an indexed plugin through the public surface.

The test format, TOYA, is defined here with ``archivey.formats`` and the root API
only: a magic line, a count, one index entry per member (name, type, size, CRC-32,
data offset), then the data. Each test registers it on a registry restored afterwards
(``toya`` fixture).
"""

from __future__ import annotations

import bz2
import dataclasses
import gzip
import hashlib
import io
import logging
import lzma
import struct
import threading
import zipfile
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO

import pytest

import archivey
from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveyConfig,
    ArchiveyUsageError,
    CorruptionError,
    MemberType,
    PackageNotInstalledError,
    StreamFormat,
    TruncatedError,
    detect_format,
    format_availability,
    open_archive,
)
from archivey.detection import DetectionConfidence
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import PluginError
from archivey.formats import (
    FormatHandler,
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberDigest,
    MemberRecord,
    ReaderArchiveInfo,
    ReaderContext,
    ReaderSource,
    block_stream,
    buffered_stream,
    register_format,
)
from archivey.internal import format_args
from archivey.internal.diagnostic_contexts import (
    MemberTimestampContext,
    SymlinkTargetContext,
)
from archivey.internal.listing_limits import member_metadata_bytes
from archivey.internal.plugin_registration import registration_scope
from archivey.internal.registry import get_registry
from archivey.internal.streams.streamtools import OverReadError
from archivey.types import (
    CompressionAlgorithm,
    CompressionMethod,
    ContainerFormat,
    FormatSupport,
    HashAlgorithm,
)
from tests.conftest import requires, requires_zstd
from tests.streams_util import NonSeekableBytesIO

_MAGIC = b"TOYARC1\n"


TOYA = ArchiveFormat(ContainerFormat("toya"), StreamFormat.UNCOMPRESSED)


def build_toya(
    entries: list[tuple[str | bytes, MemberType, bytes]],
    *,
    sizes: dict[int, int] | None = None,
    crcs: dict[int, int] | None = None,
) -> bytes:
    """A TOYA archive; ``sizes`` and ``crcs`` override what the index declares."""
    names = [n.encode() if isinstance(n, str) else n for n, _, _ in entries]
    index_len = 12 + sum(2 + len(n) + 1 + 4 + 4 + 8 for n in names)
    index = bytearray(_MAGIC + struct.pack("<I", len(entries)))
    data = bytearray()
    for i, ((_, kind, payload), name) in enumerate(zip(entries, names, strict=True)):
        size = (sizes or {}).get(i, len(payload))
        crc = (crcs or {}).get(i, zlib.crc32(payload))
        index += struct.pack("<H", len(name)) + name
        index += struct.pack("<BIIQ", kind is MemberType.DIRECTORY, size, crc, 0)
        struct.pack_into("<Q", index, len(index) - 8, index_len + len(data))
        data += payload
    return bytes(index + data)


class ToyReader(IndexedReader[tuple[int, int]]):
    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        self._source = source
        self._context = context
        head = source.read_at(0, 12)
        if len(head) < 12:
            raise TruncatedError("TOYA index is cut short")
        (self._count,) = struct.unpack_from("<I", head, 8)

    def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
        pos = 12
        for _ in range(self._count):
            (name_len,) = self._source.read_struct(pos, "<H")
            raw = self._source.read_exact(pos + 2, name_len)
            pos += 2 + name_len
            is_dir, size, crc, offset = self._source.read_struct(pos, "<BIIQ")
            pos += 17
            kind = MemberType.DIRECTORY if is_dir else MemberType.FILE
            member = ArchiveMember(
                type=kind,
                name=self._context.decode_name(raw),
                raw_name=raw,
                size=0 if is_dir else size,
                hashes={} if is_dir else {HashAlgorithm.CRC32: crc.to_bytes(4)},
            )
            yield MemberRecord(member, locator=(offset, size))

    def open_member(
        self, member: ArchiveMember, locator: tuple[int, int]
    ) -> MemberData:
        offset, size = locator
        return MemberData(self._source.view(offset, size))

    def archive_info(self) -> ReaderArchiveInfo:
        return ReaderArchiveInfo(format_version="1", comment="toy")


class ToyHandler(IndexedFormatHandler):
    format = TOYA
    extensions = (".toya",)
    magic = (Magic(0, _MAGIC),)
    uses_encoding = True

    def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
        return ToyReader(source, context)


@pytest.fixture
def clean_registry() -> Iterator[None]:
    with registration_scope():
        yield


@pytest.fixture
def toya(clean_registry: None) -> ArchiveFormat:
    register_format(ToyHandler)
    return TOYA


_ENTRIES: list[tuple[str | bytes, MemberType, bytes]] = [
    ("docs", MemberType.DIRECTORY, b""),
    ("docs/a.txt", MemberType.FILE, b"alpha\n"),
    ("b.bin", MemberType.FILE, bytes(range(256)) * 4),
]


def _write(tmp_path: Path, data: bytes, name: str = "t.toya") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def test_format_identity() -> None:
    assert TOYA.display_name == "toya"  # not registered here
    assert TOYA.file_extension() == "toya"
    assert TOYA.container == ContainerFormat("toya")
    assert ArchiveFormat(ContainerFormat("toya"), "uncompressed") == TOYA


def test_open_list_and_read(toya: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path) as reader:
        assert reader.format == toya
        assert reader.format_info is not None
        assert reader.format_info.provider is None
        names = [m.name for m in reader.members()]
        assert names == ["docs/", "docs/a.txt", "b.bin"]
        assert reader.read("docs/a.txt") == b"alpha\n"
        with reader.open("b.bin") as stream:
            assert stream.read() == bytes(range(256)) * 4
            assert stream.verified is archivey.types.Verification.CHECKSUM
        info = reader.info
        assert info.format == toya
        assert info.comment == "toy"
        assert info.format_version == "1"


def test_stream_members_and_extract(toya: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path, streaming=True) as reader:
        seen = {
            m.name: (s.read() if s is not None else None)
            for m, s in reader.stream_members()
        }
    assert seen["docs/a.txt"] == b"alpha\n"
    dest = tmp_path / "out"
    with open_archive(path) as reader:
        reader.extract_all(dest, on_problem="continue")
    assert (dest / "docs" / "a.txt").read_bytes() == b"alpha\n"
    assert (dest / "b.bin").read_bytes() == bytes(range(256)) * 4


def test_detection(toya: ArchiveFormat, tmp_path: Path) -> None:
    data = build_toya(_ENTRIES)
    info = detect_format(io.BytesIO(data))
    assert info.format == toya
    assert info.detected_by == "magic"
    assert info.provider is None
    by_name = detect_format(_write(tmp_path, b"not toya at all", "x.toya"))
    assert by_name.format == toya
    assert by_name.detected_by == "extension"
    assert detect_format(io.BytesIO(b"PK\x05\x06" + bytes(18))).provider == "archivey"


def test_format_spelling_and_queries(toya: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toya(_ENTRIES), "t.bin")
    with open_archive(path, format="toya") as reader:
        assert reader.format == toya
    assert format_availability("toya").support is FormatSupport.FULL
    assert toya in archivey.core.list_known_formats()
    assert toya in archivey.core.list_supported_formats()


def test_short_member_raises_truncated(toya: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toya(_ENTRIES, sizes={2: 4096}))
    with open_archive(path) as reader, pytest.raises(TruncatedError):
        reader.read("b.bin")


def test_wrong_digest_raises(toya: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toya(_ENTRIES, crcs={1: 0}))
    with open_archive(path) as reader, pytest.raises(CorruptionError):
        reader.read("docs/a.txt")


def test_dotdot_member_not_written_outside(toya: ArchiveFormat, tmp_path: Path) -> None:
    entries = [("../escape.txt", MemberType.FILE, b"x"), *_ENTRIES[1:]]
    path = _write(tmp_path, build_toya(entries))
    dest = tmp_path / "out"
    dest.mkdir()
    with open_archive(path) as reader:
        reader.extract_all(dest, on_problem="continue")
    assert not (tmp_path / "escape.txt").exists()
    assert (dest / "docs" / "a.txt").read_bytes() == b"alpha\n"
    assert (dest / "b.bin").exists()


def test_name_is_normalized(toya: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toya([("./a//b.txt", MemberType.FILE, b"b")]))
    with open_archive(path) as reader:
        (member,) = reader.members()
        assert member.name == "a/b.txt"
        assert reader.diagnostics.counts.get(
            archivey.DiagnosticCode.MEMBER_NAME_NORMALIZED
        )


def test_builtin_magic_wins(clean_registry: None) -> None:

    class ZipLikeHandler(ToyHandler):
        format = ArchiveFormat(ContainerFormat("ziplike"), StreamFormat.UNCOMPRESSED)
        extensions = ()
        # More than ZIP's own four bytes, which registration would refuse.
        magic = (Magic(0, b"PK\x03\x04\x14\x00"),)

    register_format(ZipLikeHandler)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a", b"a")
    assert detect_format(io.BytesIO(buf.getvalue())).format == ArchiveFormat.ZIP


def _hybrid_iso() -> bytes:
    """A pycdlib image with the MBR boot signature an isohybrid image carries at 510."""
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3)
    iso.add_fp(io.BytesIO(b"alpha"), 5, "/A.TXT;1")
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    image = bytearray(out.getvalue())
    image[510:512] = b"\x55\xaa"
    return bytes(image)


def _sfx_zip() -> bytes:
    from tests.test_sfx import _pe_stub

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a", b"a")
    return _pe_stub() + buf.getvalue()


@pytest.mark.parametrize(
    ("build", "magic", "expected"),
    [
        pytest.param(
            _hybrid_iso,
            Magic(510, b"\x55\xaa"),
            ArchiveFormat("iso"),
            id="far-magic",
            marks=requires("pycdlib"),
        ),
        pytest.param(_sfx_zip, Magic(0, b"MZ"), ArchiveFormat.ZIP, id="sfx-scan"),
    ],
)
def test_builtin_magic_past_the_start_wins_over_plugin_near_magic(
    clean_registry: None,
    build: Callable[[], bytes],
    magic: Magic,
    expected: ArchiveFormat,
) -> None:
    """A plugin's magic near the start counts only when no built-in signal matched,
    and that includes the signals detection looks for further in: ISO's ``CD001`` at
    32 769, and an archive behind an executable stub."""
    data = build()
    assert detect_format(io.BytesIO(data)).format == expected

    class OverlapHandler(ToyHandler):
        format = ArchiveFormat(ContainerFormat("overlap"), StreamFormat.UNCOMPRESSED)
        extensions = ()

    OverlapHandler.magic = (magic,)
    register_format(OverlapHandler)
    assert detect_format(io.BytesIO(data)).format == expected
    # Where no built-in signal matches, the plugin's magic still finds its format.
    other = bytearray(64 * 1024)
    other[magic.offset : magic.offset + len(magic.data)] = magic.data
    assert detect_format(io.BytesIO(bytes(other))).format == OverlapHandler.format


@pytest.mark.parametrize(
    ("attrs", "match"),
    [
        ({"extensions": (".zip",)}, "already claimed"),
        ({"extensions": ("toya",)}, "a dot followed by"),
        ({"extensions": (".",)}, "a dot followed by"),
        ({"extensions": (".ZIP",)}, "already claimed by ZIP"),
        ({"magic": (Magic(-1, b"x"),)}, "non-negative offset"),
        ({"magic": (Magic(0, b""),)}, "non-negative offset"),
        ({"probe": 3}, "must be callable"),
        ({"requires": "zlib"}, "requires must be a tuple of module names"),
        ({"format": "toya"}, "must be an ArchiveFormat"),
        ({"format": ArchiveFormat.ZIP}, "is a built-in format's"),
        (
            {"format": ArchiveFormat(ContainerFormat("toya"), StreamFormat.GZIP)},
            "UNCOMPRESSED stream: an indexed format inside a compression stream",
        ),
    ],
)
def test_registration_refusals(
    clean_registry: None, attrs: dict[str, object], match: str
) -> None:
    bad = type("BadHandler", (ToyHandler,), attrs)
    with pytest.raises(ArchiveyUsageError, match=match):
        register_format(bad)


def test_an_indexed_format_gets_no_compressed_forms(toya: ArchiveFormat) -> None:
    """Only a sequential format is read inside a compression stream: an indexed one
    gets no compressed pairs, no compound extensions and no inner magic, so a gzip
    whose decoded start is the format's magic stays a gzip."""
    toya_gz = ArchiveFormat(ContainerFormat("toya"), StreamFormat.GZIP)
    assert toya_gz not in archivey.core.list_known_formats()
    registry = get_registry()
    assert ".toya.gz" not in registry.extension_map()
    assert all(sig.format != toya for sig in registry.inner_magic_entries())
    data = lzma.compress(build_toya(_ENTRIES), format=lzma.FORMAT_XZ)
    assert detect_format(io.BytesIO(data)).format == ArchiveFormat.XZ


def test_registration_refuses_clashes(clean_registry: None) -> None:
    register_format(ToyHandler)
    with pytest.raises(ArchiveyUsageError, match="already registered"):
        register_format(ToyHandler)

    # Another spelling of a name (its case, "-" for "_", a constant's own name), and a
    # name a compression has, are taken too: ``ArchiveFormat("raw-stream")`` is the
    # built-in format.
    for container in map(
        ContainerFormat,
        ("zip", "toya", "TOYA", "Zip", "xz", "raw-stream", "seven_z", "gzip"),
    ):
        plugin = type(
            "Clash",
            (ToyHandler,),
            {
                "format": ArchiveFormat(container, StreamFormat.UNCOMPRESSED),
                "extensions": (),
            },
        )
        with pytest.raises(ArchiveyUsageError, match="already|built-in"):
            register_format(plugin)
    dashed, folded = (
        type(
            "Spelled",
            (ToyHandler,),
            {
                "format": ArchiveFormat(ContainerFormat(name)),
                "extensions": (),
                "magic": (),
            },
        )
        for name in ("toy-b", "Toy_B")
    )
    register_format(dashed)
    with pytest.raises(ArchiveyUsageError, match="already used by another plugin"):
        register_format(folded)
    with pytest.raises(ArchiveyUsageError):
        register_format(int)  # type: ignore[arg-type]


def test_a_signature_another_format_has_is_refused(clean_registry: None) -> None:
    """The one registered first would silently win, so the second is refused, as an
    installed package's format is."""
    register_format(ToyHandler)
    taken = (ToyHandler.magic[0], Magic(0, b"PK\x03\x04"))
    for magic, owner in zip(taken, ("TOYA", "ZIP"), strict=True):
        clash = type(
            "Clash",
            (ToyHandler,),
            {
                "format": ArchiveFormat(ContainerFormat("toyc")),
                "extensions": (),
                "magic": (Magic(0, b"free"), magic),
            },
        )
        with pytest.raises(ArchiveyUsageError, match=f"at offset 0 is {owner}'s"):
            register_format(clash)
    clash.magic = (Magic(1, b"PK\x03\x04"), Magic(0, b"PK\x03\x04\x99"))
    register_format(clash)


def test_a_handler_of_no_shape_is_refused(clean_registry: None) -> None:
    """``FormatHandler`` is the base of both shapes; a direct subclass opens neither
    reader, so registering it is refused."""

    class NoShape(FormatHandler):
        format = ArchiveFormat(ContainerFormat("neither"), StreamFormat.UNCOMPRESSED)

    with pytest.raises(ArchiveyUsageError, match="IndexedFormatHandler or a"):
        register_format(NoShape)


def test_the_non_seekable_reason_reaches_a_pipe(
    clean_registry: None, tmp_path: Path
) -> None:
    """An indexed plugin's ``non_seekable_reason`` is what a pipe is told, and
    without one a generic reason stands in."""
    register_format(ToyHandler)
    data = build_toya(_ENTRIES)
    with pytest.raises(
        archivey.exceptions.StreamNotSeekableError, match="random access"
    ):
        open_archive(NonSeekableBytesIO(data), format=ToyHandler.format)

    class ReasonedHandler(ToyHandler):
        format = ArchiveFormat(ContainerFormat("reasoned"), StreamFormat.UNCOMPRESSED)
        extensions = (".reasoned",)
        magic = ()
        non_seekable_reason = "its toy index is at the end"

    register_format(ReasonedHandler)
    with pytest.raises(
        archivey.exceptions.StreamNotSeekableError, match="toy index is at the end"
    ):
        open_archive(NonSeekableBytesIO(data), format=ReasonedHandler.format)


def test_missing_requirement(clean_registry: None, tmp_path: Path) -> None:

    class NeedsHandler(ToyHandler):
        format = ArchiveFormat(ContainerFormat("needsmod"), StreamFormat.UNCOMPRESSED)
        extensions = (".needsmod",)
        magic = ()
        requires = ("archivey_no_such_module_for_test",)
        install_hint = "pip install no-such-module"

    register_format(NeedsHandler)
    availability = format_availability(NeedsHandler.format)
    assert availability.support is FormatSupport.NONE
    assert availability.missing[0].advice == "pip install no-such-module"
    path = _write(tmp_path, build_toya(_ENTRIES), "t.needsmod")
    with pytest.raises(PackageNotInstalledError):
        open_archive(path)


def test_translate_exception(clean_registry: None, tmp_path: Path) -> None:
    class Failing(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            raise ValueError("bad index")

        def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
            if isinstance(exc, ValueError):
                return CorruptionError(str(exc))
            return None

    class FailingHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return Failing(source, context)

    register_format(FailingHandler)
    path = _write(tmp_path, build_toya(_ENTRIES))
    with (
        open_archive(path) as reader,
        pytest.raises(CorruptionError, match="bad index"),
    ):
        reader.members()


def test_concurrent_reader(toya: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path, concurrent_operations=True) as reader:
        a = reader.open("docs/a.txt")
        b = reader.open("b.bin")
        assert a.read(2) == b"al"
        assert b.read(3) == bytes(range(3))
        assert a.read() == b"pha\n"
        a.close()
        b.close()


def test_cli_lists_plugin_format(
    toya: ArchiveFormat, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from archivey.cli.main import main

    path = _write(tmp_path, build_toya(_ENTRIES))
    assert main(["list", str(path)]) == 0
    assert "docs/a.txt" in capsys.readouterr().out


def _plugin_with(
    name: str,
    *,
    reader: type[ToyReader] = ToyReader,
    provider: str | None = None,
    **attrs: object,
) -> type[ToyHandler]:
    """A TOYA variant registered under its own container, reading with ``reader``."""
    fmt = ArchiveFormat(name)

    def open_(
        self: IndexedFormatHandler, source: ReaderSource, context: ReaderContext
    ) -> ToyReader:
        return reader(source, context)

    body: dict[str, object] = {
        "format": fmt,
        "extensions": (f".{name}",),
        "magic": (),
        "open": open_,
    }
    body.update(attrs)
    plugin = type(f"{name.title()}Plugin", (ToyHandler,), body)
    register_format(plugin, provider=provider)
    return plugin


@pytest.mark.parametrize(
    ("container_name", "owner"),
    [
        ("tar.gz", "TAR_GZ"),
        ("TAR_GZ", "TAR_GZ"),
    ],
)
def test_registration_refuses_a_taken_spelling(
    clean_registry: None, container_name: str, owner: str
) -> None:
    """A container name that spells another format is refused, so a
    plugin never registers with no ``format=`` spelling of its own."""
    plugin = type(
        "Taken",
        (ToyHandler,),
        {
            "format": ArchiveFormat(ContainerFormat(container_name)),
            "extensions": (),
        },
    )
    with pytest.raises(ArchiveyUsageError, match=f"already names {owner};"):
        register_format(plugin)


def test_a_plugin_may_take_the_name_of_a_removed_constant(clean_registry: None) -> None:
    """``ArchiveFormat.BROTLI`` is gone, so ``"brotli"`` is free. ``"br"`` is not."""
    plugin = _plugin_with("brotli", extensions=(".toya",))
    assert format_availability("brotli").format == plugin.format
    assert format_availability("br").format == ArchiveFormat(
        ContainerFormat.RAW_STREAM, StreamFormat("br")
    )


def test_unknown_format_message_lists_plugins(
    toya: ArchiveFormat, tmp_path: Path
) -> None:
    path = _write(tmp_path, build_toya(_ENTRIES))
    with pytest.raises(ArchiveyUsageError, match="'toya'"):
        open_archive(path, format="toyaa")


def test_registration_scope_undoes_registration() -> None:
    with registration_scope():
        register_format(ToyHandler)
        assert TOYA in archivey.core.list_known_formats()
    assert TOYA not in archivey.core.list_known_formats()
    with pytest.raises(ArchiveyUsageError):
        format_args.coerce_archive_format("toya", call="test")
    with registration_scope():
        register_format(ToyHandler)


def test_checked_counts_as_checksum(clean_registry: None, tmp_path: Path) -> None:
    """A member with no checksum archivey can compute reaches CONTENT only when the
    plugin says its library checked the data."""

    class Unhashed(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes = {}
                yield record

    class Checked(Unhashed):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            data = super().open_member(member, locator)
            return MemberData(data.stream, checked=True)

    _plugin_with("unhashed", reader=Unhashed)
    _plugin_with("checked", reader=Checked)
    for ext, expected in (
        ("unhashed", archivey.types.Verification.LENGTH),
        ("checked", archivey.types.Verification.CHECKSUM),
    ):
        path = _write(tmp_path, build_toya(_ENTRIES), f"t.{ext}")
        with open_archive(path) as reader, reader.open("docs/a.txt") as stream:
            assert stream.read() == b"alpha\n"
            assert stream.verified is expected


def test_a_crc32_from_open_member_is_checked(
    clean_registry: None, tmp_path: Path
) -> None:
    """A checksum known only once the member is opened is checked like a listed one."""

    class LateHash(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes = {}
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            data = super().open_member(member, locator)
            crc = 0 if member.name == "b.bin" else zlib.crc32(b"alpha\n")
            return MemberData(
                data.stream, digests=(MemberDigest("crc32", crc.to_bytes(4)),)
            )

    _plugin_with("latehash", reader=LateHash)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.latehash")
    with open_archive(path) as reader:
        with reader.open("docs/a.txt") as stream:
            assert stream.read() == b"alpha\n"
            assert stream.verified is archivey.types.Verification.CHECKSUM
        with pytest.raises(CorruptionError):
            reader.read("b.bin")


@pytest.mark.parametrize(
    ("local", "listed", "fails"),
    [
        ("good", None, None),
        ("good", "good", None),
        ("bad", "good", "'crc32 from open_member\\(\\)'"),
        ("good", "bad", "'crc32'"),
    ],
)
def test_a_listed_and_an_opened_crc32_are_both_checked(
    clean_registry: None,
    tmp_path: Path,
    local: str,
    listed: str | None,
    fails: str | None,
) -> None:
    """An index CRC and a local-header CRC that disagree: neither replaces the other,
    so the read fails whichever of the two is wrong."""
    good = zlib.crc32(b"alpha\n").to_bytes(4)
    value = {"good": good, "bad": b"\0\0\0\0"}

    class TwoValues(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes = (
                    {} if listed is None else {HashAlgorithm.CRC32: value[listed]}
                )
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            data = super().open_member(member, locator)
            return MemberData(
                data.stream, digests=(MemberDigest("CRC32", value[local]),)
            )

    _plugin_with("twovalues", reader=TwoValues)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.twovalues")
    with open_archive(path) as reader:
        if fails is None:
            with reader.open("docs/a.txt") as stream:
                assert stream.read() == b"alpha\n"
                assert stream.verified is archivey.types.Verification.CHECKSUM
        else:
            # The error names the value that failed.
            with pytest.raises(CorruptionError, match=fails):
                reader.read("docs/a.txt")


def test_an_opened_crc32_is_published_on_the_member(
    clean_registry: None, tmp_path: Path
) -> None:
    """As a built-in format publishes a local header's CRC-32, so does a plugin's."""
    crc = zlib.crc32(b"alpha\n").to_bytes(4)

    class LateCrc(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes = {}
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            data = super().open_member(member, locator)
            return MemberData(data.stream, digests=(MemberDigest("crc32", crc),))

    _plugin_with("latecrc", reader=LateCrc)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.latecrc")
    with open_archive(path) as reader:
        member = reader.get("docs/a.txt")
        assert member.hashes == {}
        assert reader.read(member) == b"alpha\n"
        assert member.hashes == {HashAlgorithm.CRC32: crc}
        assert reader.read(member) == b"alpha\n"


@pytest.mark.parametrize(
    ("listed", "opened", "fails"),
    [
        ("good", "good", None),
        ("good", "bad", "'sum16 from open_member\\(\\)'"),
        ("bad", "good", "'sum16'"),
    ],
)
def test_a_listed_name_outside_hashalgorithm_uses_the_plugins_hasher(
    clean_registry: None,
    tmp_path: Path,
    listed: str,
    opened: str,
    fails: str | None,
) -> None:
    """A listed hash keyed by a plain name (outside the typed contract, accepted at
    runtime) and a digest of that name are reconciled: the listed value is checked
    with the plugin's hasher, as archivey has none of its own for ``sum16``, and an
    opened value that differs is checked too. When the two agree, one check runs."""
    value = {"good": _sum16(b"alpha\n"), "bad": b"\0\0"}

    class ListedSum16(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes = {"sum16": value[listed]}  # type: ignore[dict-item]
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            data = super().open_member(member, locator)
            return MemberData(
                data.stream, digests=(MemberDigest("SUM16", value[opened], _Sum16),)
            )

    _plugin_with("listedsum16", reader=ListedSum16)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.listedsum16")
    with open_archive(path) as reader:
        if fails is None:
            with reader.open("docs/a.txt") as stream:
                assert stream.read() == b"alpha\n"
                assert stream.verified is archivey.types.Verification.CHECKSUM
        else:
            with pytest.raises(CorruptionError, match=fails):
                reader.read("docs/a.txt")


def test_a_listed_name_archivey_can_hash_keeps_archiveys_hasher(
    clean_registry: None, tmp_path: Path
) -> None:
    """A listed ``sha1`` that the plugin also reports is hashed by hashlib, not by the
    plugin's hasher: a broken plugin hasher does not decide the member's check."""
    good = hashlib.sha1(b"alpha\n").digest()

    class Broken:
        def update(self, data: bytes, /) -> None:
            pass

        def digest(self) -> bytes:
            return bytes(20)

    class ListedSha1(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes = {"sha1": good}  # type: ignore[dict-item]
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            data = super().open_member(member, locator)
            return MemberData(
                data.stream, digests=(MemberDigest("sha1", good, Broken),)
            )

    _plugin_with("listedsha1", reader=ListedSha1)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.listedsha1")
    with open_archive(path) as reader, reader.open("docs/a.txt") as stream:
        assert stream.read() == b"alpha\n"
        assert stream.verified is archivey.types.Verification.CHECKSUM


def test_long_member_raises_corruption(clean_registry: None, tmp_path: Path) -> None:
    class Overrun(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, size = locator
            return MemberData(self._source.view(offset, size + 3))

    _plugin_with("overrun", reader=Overrun)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.overrun")
    with open_archive(path) as reader, pytest.raises(CorruptionError):
        reader.read("docs/a.txt")


def test_probe_detects_a_format_with_no_magic(clean_registry: None) -> None:
    seen: list[bytes] = []

    def probe(prefix: bytes) -> DetectionConfidence:
        seen.append(prefix)
        return (
            DetectionConfidence.PROBABLE
            if prefix.startswith(_MAGIC)
            else DetectionConfidence.REJECTED
        )

    plugin = _plugin_with("probed", probe=probe)
    # Like a built-in probe, it runs on a nameless source only when asked to.
    config = archivey.ArchiveyConfig(always_probe_content=True)
    info = detect_format(io.BytesIO(build_toya(_ENTRIES)), config=config)
    assert info.format == plugin.format
    assert info.detected_by == "content_probe"
    assert info.provider is None
    assert seen
    with pytest.raises(archivey.FormatDetectionError):
        detect_format(io.BytesIO(b"nothing here" * 10), config=config)


@pytest.mark.parametrize("name", ["a.zip", "a.tar", "a.iso"])
def test_probe_does_not_run_on_a_name_another_format_owns(
    clean_registry: None, tmp_path: Path, name: str
) -> None:
    # Every plugin format shares the UNCOMPRESSED stream with ZIP and TAR, so the
    # name gate must match the format, not the stream.
    calls: list[bytes] = []

    def probe(prefix: bytes) -> DetectionConfidence:
        calls.append(prefix)
        return DetectionConfidence.PROBABLE

    plugin = _plugin_with("probed", probe=probe)
    data = build_toya(_ENTRIES)
    assert detect_format(_write(tmp_path, data, name)).format != plugin.format
    assert not calls
    assert detect_format(_write(tmp_path, data, "a.probed")).format == plugin.format
    assert calls


def test_a_probe_grades_its_match(clean_registry: None, tmp_path: Path) -> None:
    """A probe answers with a verdict: ``REJECTED`` for no, ``GUESS`` for a weak match,
    ``PROBABLE`` for a match. Core reports the grade, and raises a weak match to
    ``PROBABLE`` when the source's extension names the format."""
    verdict: list[DetectionConfidence] = [DetectionConfidence.GUESS]

    def probe(prefix: bytes) -> DetectionConfidence:
        return verdict[0] if prefix.startswith(_MAGIC) else DetectionConfidence.REJECTED

    plugin = _plugin_with("graded", probe=probe)
    data = build_toya(_ENTRIES)
    config = archivey.ArchiveyConfig(always_probe_content=True)
    info = detect_format(io.BytesIO(data), config=config)
    assert (info.format, info.confidence) == (plugin.format, DetectionConfidence.GUESS)
    named = detect_format(_write(tmp_path, data, "a.graded"))
    assert (named.format, named.confidence) == (
        plugin.format,
        DetectionConfidence.PROBABLE,
    )
    verdict[0] = DetectionConfidence.PROBABLE
    info = detect_format(io.BytesIO(data), config=config)
    assert info.confidence is DetectionConfidence.PROBABLE
    verdict[0] = DetectionConfidence.REJECTED
    with pytest.raises(archivey.FormatDetectionError):
        detect_format(io.BytesIO(data), config=config)


def test_an_indexed_probe_does_not_claim_a_compressed_stream(
    clean_registry: None,
) -> None:
    """An indexed format is not read inside a compressor, so its probe does not name
    one there: the gzip stays a gzip, even with every probe asked for."""
    plugin = _plugin_with(
        "indexedprobe",
        probe=lambda prefix: (
            DetectionConfidence.PROBABLE
            if prefix.startswith(_MAGIC)
            else DetectionConfidence.REJECTED
        ),
    )
    config = archivey.ArchiveyConfig(always_probe_content=True)
    data = build_toya(_ENTRIES)
    assert detect_format(io.BytesIO(data), config=config).format == plugin.format
    info = detect_format(io.BytesIO(gzip.compress(data, mtime=0)), config=config)
    assert info.format == ArchiveFormat.GZ


@pytest.mark.parametrize(
    ("window", "whole"),
    [
        (DetectionConfidence.GUESS, DetectionConfidence.PROBABLE),
        (DetectionConfidence.PROBABLE, DetectionConfidence.GUESS),
    ],
)
def test_the_whole_source_verdict_is_the_one_reported(
    clean_registry: None, window: DetectionConfidence, whole: DetectionConfidence
) -> None:
    """When detection runs the probe again on the whole source, that answer stands:
    the probe has seen more."""
    footer = b"TOYA-END"

    def probe(prefix: bytes) -> DetectionConfidence:
        if not prefix.startswith(_MAGIC):
            return DetectionConfidence.REJECTED
        return whole if prefix.endswith(footer) else window

    plugin = _plugin_with("footed", probe=probe)
    data = build_toya(_ENTRIES) + b"\0" * 5000 + footer
    config = archivey.ArchiveyConfig(always_probe_content=True)
    info = detect_format(io.BytesIO(data), config=config)
    assert (info.format, info.confidence) == (plugin.format, whole)


@pytest.mark.parametrize(
    "answer",
    [None, True, 1, "yes", DetectionConfidence.CERTAIN],
    ids=["none", "bool", "int", "str", "certain"],
)
def test_a_probe_that_answers_with_no_verdict_is_no_match(
    clean_registry: None, caplog: pytest.LogCaptureFixture, answer: object
) -> None:
    """A bool, as probes returned before 0.6.0, is no verdict, and neither is
    ``None``, which a probe that forgets a ``return`` gives, nor ``CERTAIN``, which
    only a signature gives. Each is a plugin bug: no match,
    logged as a probe that raises is."""
    _plugin_with("unsure", probe=lambda prefix: answer)
    config = archivey.ArchiveyConfig(always_probe_content=True)
    with (
        caplog.at_level(logging.DEBUG, logger="archivey.detection"),
        pytest.raises(archivey.FormatDetectionError),
    ):
        detect_format(io.BytesIO(build_toya(_ENTRIES)), config=config)
    levels = [r.levelno for r in caplog.records if "plugin probe" in r.getMessage()]
    assert levels == [logging.WARNING]


def test_archive_info_fields(toya: ArchiveFormat, tmp_path: Path) -> None:
    class Solid(ToyReader):
        listing_cost = archivey.cost.ListingCost.REQUIRES_SCANNING

        def archive_info(self) -> ReaderArchiveInfo:
            return ReaderArchiveInfo(is_solid=True, extra={"solid.blocks": 1})

    _plugin_with("solid", reader=Solid)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.solid")
    with open_archive(path, format="solid") as reader:
        info = reader.info
        assert info.is_solid
        assert info.cost.access_cost is archivey.cost.AccessCost.SOLID
        assert info.cost.listing_cost is archivey.cost.ListingCost.REQUIRES_SCANNING
        assert info.extra["solid.blocks"] == 1
    with open_archive(_write(tmp_path, build_toya(_ENTRIES))) as reader:
        assert reader.info.cost.access_cost is archivey.cost.AccessCost.DIRECT
        assert reader.info.cost.listing_cost is archivey.cost.ListingCost.INDEXED


@pytest.mark.parametrize("declared", archivey.cost.ListingCost)
def test_a_reader_declares_its_listing_cost(
    clean_registry: None, tmp_path: Path, declared: archivey.cost.ListingCost
) -> None:
    class Declaring(ToyReader):
        listing_cost = declared

    _plugin_with("declaring", reader=Declaring)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.declaring")
    with open_archive(path, format="declaring") as reader:
        cost = reader.info.cost
        assert cost.listing_cost is declared
        assert cost.access_cost is archivey.cost.AccessCost.DIRECT
        # A peek must stay cheap, so it lists the members only from an index.
        peeked = reader.members_report_if_available() is not None
        assert peeked is (declared is archivey.cost.ListingCost.INDEXED)


def test_a_wrong_listing_cost_declaration_is_a_plugin_bug(
    clean_registry: None, tmp_path: Path
) -> None:
    closed: list[str] = []

    class Recording(ToyReader):
        def close(self) -> None:
            closed.append(type(self).__name__)
            raise RuntimeError("does not replace the error being raised")

    class Outdated(Recording):
        member_list_upfront = False

    class NotACost(Recording):
        listing_cost = "indexed"  # type: ignore[assignment]

    _plugin_with("outdated", reader=Outdated)
    _plugin_with("notacost", reader=NotACost)
    data = build_toya(_ENTRIES)
    with pytest.raises(PluginError, match="Outdated sets member_list_upfront"):
        open_archive(_write(tmp_path, data, "t.outdated"))
    with pytest.raises(PluginError, match=r"NotACost\.listing_cost is str, not a List"):
        open_archive(_write(tmp_path, data, "t.notacost"))
    # A reader refused at open still gives back what its open() acquired.
    assert closed == ["Outdated", "NotACost"]


@pytest.mark.parametrize("known", [{}, {"member_list_upfront": False}])
def test_a_reader_that_answers_any_name_is_not_an_outdated_one(
    clean_registry: None, tmp_path: Path, known: dict[str, object]
) -> None:
    class Proxy(ToyReader):
        def __getattr__(self, name: str) -> object:
            return known[name]

    _plugin_with("proxy", reader=Proxy)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.proxy")
    with open_archive(path, format="proxy") as reader:
        assert reader.info.cost.listing_cost is archivey.cost.ListingCost.INDEXED


def test_a_failed_open_closes_the_source(clean_registry: None, tmp_path: Path) -> None:
    sources: list[ReaderSource] = []

    def refuse(
        self: IndexedFormatHandler, source: ReaderSource, context: ReaderContext
    ) -> ToyReader:
        sources.append(source)
        raise archivey.CorruptionError("no")

    _plugin_with("refusing", open=refuse)
    with pytest.raises(archivey.CorruptionError, match="no"):
        open_archive(
            _write(tmp_path, build_toya(_ENTRIES), "t.refusing"), format="refusing"
        )
    with pytest.raises(ValueError, match="closed"):
        sources[0].view(0, 1)


def test_archive_info_errors_are_translated(
    clean_registry: None, tmp_path: Path
) -> None:
    class Failing(ToyReader):
        def archive_info(self) -> ReaderArchiveInfo:
            raise ValueError("bad header")

        def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
            if isinstance(exc, ValueError):
                return CorruptionError(str(exc))
            return None

    _plugin_with("badinfo", reader=Failing)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.badinfo")
    with (
        open_archive(path) as reader,
        pytest.raises(CorruptionError, match="bad header"),
    ):
        reader.info  # noqa: B018


def test_decode_name_fallbacks(toya: ArchiveFormat, tmp_path: Path) -> None:
    path = _write(tmp_path, build_toya([(b"caf\xe9.txt", MemberType.FILE, b"x")]))
    with open_archive(
        path, config=ArchiveyConfig(fallback_encoding="latin-1")
    ) as reader:
        assert [m.name for m in reader.members()] == ["café.txt"]
    with open_archive(path) as reader:
        (member,) = reader.members()
        assert member.name == "caf\udce9.txt"
        assert member.raw_name == b"caf\xe9.txt"


def test_plugin_source_path_and_size(clean_registry: None, tmp_path: Path) -> None:
    seen: list[tuple[Path | None, int]] = []

    class Recording(ToyReader):
        def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
            super().__init__(source, context)
            seen.append((source.path, source.size))

    _plugin_with("rec", reader=Recording)
    data = build_toya(_ENTRIES)
    path = _write(tmp_path, data, "t.rec")
    with open_archive(path):
        pass
    with open_archive(io.BytesIO(data), format="rec"):
        pass
    assert seen == [(path, len(data)), (None, len(data))]


class _BroadTranslator(ToyReader):
    """Maps every exception to corruption, as a careless plugin might."""

    def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
        return CorruptionError(str(exc))


def test_interface_violations_are_not_reported_as_corruption(
    clean_registry: None, tmp_path: Path
) -> None:
    class BadData(_BroadTranslator):
        def open_member(  # type: ignore[override]
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> object:
            return self._source.view(*locator)

    class BadMember(_BroadTranslator):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            yield MemberRecord("not a member", locator=(0, 0))  # type: ignore[arg-type]

    class BadOpen(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return object()  # type: ignore[return-value]

    _plugin_with("baddata", reader=BadData)
    _plugin_with("badmember", reader=BadMember)
    _plugin_with("badopen", open=BadOpen.open)
    data = build_toya(_ENTRIES)
    with (
        open_archive(_write(tmp_path, data, "t.baddata")) as reader,
        pytest.raises(PluginError, match="not MemberData"),
    ):
        reader.read("docs/a.txt")
    with (
        open_archive(_write(tmp_path, data, "t.badmember")) as reader,
        pytest.raises(PluginError, match="not an ArchiveMember"),
    ):
        reader.members()
    with pytest.raises(PluginError, match="not an IndexedReader"):
        open_archive(_write(tmp_path, data, "t.badopen"))


class _BareView(_BroadTranslator):
    def open_member(  # type: ignore[override]
        self, member: ArchiveMember, locator: tuple[int, int]
    ) -> object:
        return self._source.view(*locator)


class _UnhashedDigest(_BroadTranslator):
    def open_member(
        self, member: ArchiveMember, locator: tuple[int, int]
    ) -> MemberData:
        data = super().open_member(member, locator)
        return data._replace(digests=(MemberDigest("weird", b"\0"),))


class _OverReadingStream(io.RawIOBase):
    """A plugin stream that breaks the read contract: one byte more than asked."""

    def __init__(self, inner: BinaryIO) -> None:
        self._inner = inner

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1, /) -> bytes:
        data = self._inner.read(n)
        return data if n < 0 else data.ljust(n + 1, b"!")


class _OverReadingBufferedStream(io.BufferedIOBase):
    """The same bug in a plugin's own ``io.BufferedIOBase`` subclass: the base class
    promises nothing about a ``read`` the plugin wrote itself."""

    def __init__(self, inner: BinaryIO) -> None:
        self._inner = inner

    def readable(self) -> bool:
        return True

    def read(self, n: int | None = -1, /) -> bytes:
        data = self._inner.read(n)
        return data if n is None or n < 0 else data.ljust(n + 1, b"!")


class _OverReadingBuffered(_BroadTranslator):
    def open_member(
        self, member: ArchiveMember, locator: tuple[int, int]
    ) -> MemberData:
        data = super().open_member(member, locator)
        return data._replace(stream=_OverReadingBufferedStream(data.stream))


class _OverReading(_BroadTranslator):
    def open_member(
        self, member: ArchiveMember, locator: tuple[int, int]
    ) -> MemberData:
        data = super().open_member(member, locator)
        return data._replace(stream=_OverReadingStream(data.stream))


@pytest.mark.parametrize(
    ("reader", "error", "match"),
    [
        (_BareView, PluginError, "not MemberData"),
        (_UnhashedDigest, PluginError, "named 'weird'"),
        (_OverReading, ValueError, "bytes for read"),
        (_OverReadingBuffered, ValueError, "bytes for read"),
    ],
    ids=["not-member-data", "digest-without-hasher", "over-read", "over-read-buffered"],
)
@pytest.mark.parametrize(
    "access", ["read", "seek_then_read", "stream_members", "extract_all"]
)
def test_a_bad_open_member_is_not_reported_as_corruption_on_any_path(
    clean_registry: None,
    tmp_path: Path,
    reader: type[ToyReader],
    error: type[Exception],
    match: str,
    access: str,
) -> None:
    """An ``open_member`` result that breaks the interface is a plugin bug on every
    access path, also the ones that read inside the member-stream boundary, where the
    plugin's broad ``translate_exception`` would report it as corruption."""
    plugin = _plugin_with("broken", reader=reader)
    data = build_toya(_ENTRIES)
    with (
        open_archive(
            io.BytesIO(data),
            format=plugin.format,
            seekable_members=access == "seek_then_read",
        ) as archive,
        pytest.raises(error, match=match) as exc_info,
    ):
        if access == "read":
            archive.read("docs/a.txt")
        elif access == "seek_then_read":
            # A forward-only stream seeks by skipping, also on a respawn.
            with archive.open("docs/a.txt") as stream:
                stream.seek(2)
                stream.read()
        elif access == "stream_members":
            for _, stream in archive.stream_members():
                if stream is not None:
                    stream.read()
        else:
            archive.extract_all(tmp_path / "out", on_problem="continue")
    assert not isinstance(exc_info.value, CorruptionError)


class _OverReadsOnce(io.RawIOBase):
    """A plugin stream that over-reads once, by one real byte, then reads honestly:
    every byte after the bad read is one byte ahead of where the caller stands."""

    def __init__(self, inner: BinaryIO) -> None:
        self._inner = inner
        self._done = False

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1, /) -> bytes:
        if n > 0 and not self._done:
            self._done = True
            return self._inner.read(n + 1)
        return self._inner.read(n)


class _OverReadingOnce(_BroadTranslator):
    def open_member(
        self, member: ArchiveMember, locator: tuple[int, int]
    ) -> MemberData:
        data = super().open_member(member, locator)
        return data._replace(stream=_OverReadsOnce(data.stream))


@pytest.mark.parametrize("seekable", [False, True], ids=["forward", "seekable"])
def test_a_stream_that_over_read_once_serves_no_shifted_bytes(
    clean_registry: None, seekable: bool
) -> None:
    """The excess has left the plugin's stream, so every later byte from it is shifted:
    after the over-read, each read raises it again, as a damage verdict would, a seek
    back included."""
    plugin = _plugin_with("overonce", reader=_OverReadingOnce)
    payload = bytes(range(256)) * 4
    data = build_toya([("m.bin", MemberType.FILE, payload)])
    with (
        open_archive(
            io.BytesIO(data), format=plugin.format, seekable_members=seekable
        ) as archive,
        archive.open("m.bin") as stream,
    ):
        for _ in range(3):
            with pytest.raises(OverReadError):
                stream.read(100)
        if seekable:
            stream.seek(0)
            with pytest.raises(OverReadError):
                stream.read(100)


def test_a_none_yielded_part_way_is_not_the_end_of_the_listing(
    clean_registry: None,
) -> None:
    class YieldsNone(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            records = super().iter_members()
            yield next(records)
            yield None  # type: ignore[misc]
            yield from records

    plugin = _plugin_with("yieldsnone", reader=YieldsNone)
    with (
        open_archive(io.BytesIO(build_toya(_ENTRIES)), format=plugin.format) as reader,
        pytest.raises(PluginError, match="yielded NoneType, not a MemberRecord"),
    ):
        reader.members()


# ── ReaderContext.decompress ────────────────────────────────────────────────────────


def _raw_deflate(data: bytes) -> bytes:
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    return compressor.compress(data) + compressor.flush()


def _lzma_raw(data: bytes, filter_id: int) -> tuple[bytes, bytes]:
    filters = [{"id": filter_id, "dict_size": 1 << 16}]
    props = lzma._encode_filter_properties(filters[0])  # type: ignore[attr-defined]
    return lzma.compress(data, format=lzma.FORMAT_RAW, filters=filters), props


_PLAIN = b"plugin member data " * 200


def _compressed_plugin(
    method: CompressionAlgorithm | StreamFormat,
    properties: bytes | None = None,
    translated: list[Exception] | None = None,
    *,
    one_stream: bool = False,
    over_read: bool = False,
    buffered: bool = False,
) -> type[IndexedFormatHandler]:
    """A TOYA plugin whose one member is stored compressed with ``method``; the
    member's data runs to the end of the file. ``over_read`` hands the codec an input
    that returns one byte more than each read asks for (a plugin bug)."""

    class CompressedReader(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, _ = locator
            view: BinaryIO = self._source.view(offset)
            if over_read:
                wrapper = _OverReadingBufferedStream if buffered else _OverReadingStream
                view = wrapper(view)  # type: ignore[assignment]
            return MemberData(
                self._context.decompress(
                    view,
                    method,
                    size=member.size,
                    properties=properties,
                    one_stream=one_stream,
                )
            )

        def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
            if translated is not None:
                translated.append(exc)
            return None

    class CompressedHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return CompressedReader(source, context)

    return CompressedHandler


def _compressed_archive(tmp_path: Path, stored: bytes, plain: bytes = _PLAIN) -> Path:
    data = build_toya(
        [("m.bin", MemberType.FILE, stored)],
        sizes={0: len(plain)},
        crcs={0: zlib.crc32(plain)},
    )
    return _write(tmp_path, data)


def _compress(method: CompressionAlgorithm, data: bytes) -> bytes:
    if method is CompressionAlgorithm.STORED:
        return data
    if method is CompressionAlgorithm.DEFLATE:
        return _raw_deflate(data)
    if method is CompressionAlgorithm.BZIP2:
        return bz2.compress(data)
    if method is CompressionAlgorithm.DEFLATE64:
        import inflate64

        deflater = inflate64.Deflater()
        return deflater.deflate(data) + deflater.flush()
    if method is CompressionAlgorithm.ZSTD:
        from tests.conftest import zstd_backend

        return zstd_backend().compress(data)
    if method == CompressionAlgorithm("lz4"):
        import lz4.frame

        return lz4.frame.compress(data)
    if method is CompressionAlgorithm.XZ:
        return lzma.compress(data)
    if method == CompressionAlgorithm("lzw"):
        from tests.streams_util import make_unix_compress

        return make_unix_compress(data)
    if method == CompressionAlgorithm("bzip3"):
        from bz3.backends import BZ3Compressor

        compressor = BZ3Compressor(1 << 20)
        return compressor.compress(data) + compressor.flush()
    assert method == CompressionAlgorithm("brotli")
    import brotli

    return brotli.compress(data)


@pytest.mark.parametrize(
    "method",
    [
        CompressionAlgorithm.STORED,
        CompressionAlgorithm.DEFLATE,
        CompressionAlgorithm.BZIP2,
        CompressionAlgorithm.LZMA,
        CompressionAlgorithm.LZMA2,
        CompressionAlgorithm.XZ,
        pytest.param(CompressionAlgorithm.DEFLATE64, marks=requires("inflate64")),
        pytest.param(CompressionAlgorithm.ZSTD, marks=requires_zstd()),
        pytest.param(CompressionAlgorithm("lz4"), marks=requires("lz4")),
        pytest.param(CompressionAlgorithm("brotli"), marks=requires("brotli")),
        pytest.param(
            CompressionAlgorithm("lzw"),
            marks=requires("ncompress", "archivey_legacy_formats"),
        ),
        pytest.param(CompressionAlgorithm("bzip3"), marks=requires("bz3")),
    ],
)
def test_decompress_methods(
    clean_registry: None, tmp_path: Path, method: CompressionAlgorithm
) -> None:
    properties = None
    if method not in (CompressionAlgorithm.LZMA, CompressionAlgorithm.LZMA2):
        stored = _compress(method, _PLAIN)
    else:
        filter_id = (
            lzma.FILTER_LZMA1
            if method is CompressionAlgorithm.LZMA
            else lzma.FILTER_LZMA2
        )
        stored, properties = _lzma_raw(_PLAIN, filter_id)
    register_format(_compressed_plugin(method, properties))
    with (
        open_archive(_compressed_archive(tmp_path, stored)) as reader,
        reader.open("m.bin") as stream,
    ):
        assert stream.read() == _PLAIN
        assert stream.verified is archivey.types.Verification.CHECKSUM


@pytest.mark.parametrize(
    "method",
    [
        pytest.param(CompressionAlgorithm.ZSTD, marks=requires_zstd()),
        pytest.param(CompressionAlgorithm("lz4"), marks=requires("lz4")),
        CompressionAlgorithm.XZ,
    ],
)
def test_decompress_reads_every_frame(
    clean_registry: None, tmp_path: Path, method: CompressionAlgorithm
) -> None:
    """Zstd and LZ4 data may be several frames, and XZ data several streams, and a
    member reads them all."""
    half = len(_PLAIN) // 2
    stored = _compress(method, _PLAIN[:half]) + _compress(method, _PLAIN[half:])
    register_format(_compressed_plugin(method))
    with open_archive(_compressed_archive(tmp_path, stored)) as reader:
        assert reader.read("m.bin") == _PLAIN


@pytest.mark.parametrize(
    "method", [CompressionAlgorithm.DEFLATE, StreamFormat.GZIP], ids=lambda m: m.name
)
def test_decompress_refuses_a_method_the_policy_excludes(
    clean_registry: None, tmp_path: Path, method: CompressionAlgorithm | StreamFormat
) -> None:
    """A method in ``FormatPolicy(exclude=)`` refuses a plugin's decompress call for
    it, or for a stream format that decodes with it, before the codec runs."""
    stored = (
        _raw_deflate(_PLAIN)
        if method is CompressionAlgorithm.DEFLATE
        else gzip.compress(_PLAIN)
    )
    register_format(_compressed_plugin(method))
    config = archivey.ArchiveyConfig(
        formats=archivey.FormatPolicy(exclude={CompressionAlgorithm.DEFLATE})
    )
    with (
        open_archive(_compressed_archive(tmp_path, stored), config=config) as reader,
        pytest.raises(
            archivey.UnsupportedFeatureError, match=r"CompressionAlgorithm\.DEFLATE"
        ),
    ):
        reader.read("m.bin")


def test_decompress_refuses_xz_when_the_policy_excludes_lzma2(
    clean_registry: None, tmp_path: Path
) -> None:
    """xz data decodes with LZMA2, so ``exclude={LZMA2}`` refuses a plugin's
    decompress call for ``CompressionAlgorithm.XZ`` before the codec runs."""
    register_format(_compressed_plugin(CompressionAlgorithm.XZ))
    config = archivey.ArchiveyConfig(
        formats=archivey.FormatPolicy(exclude={CompressionAlgorithm.LZMA2})
    )
    with (
        open_archive(
            _compressed_archive(tmp_path, lzma.compress(_PLAIN)), config=config
        ) as reader,
        pytest.raises(
            archivey.UnsupportedFeatureError,
            match=(
                r"does not allow CompressionAlgorithm\.XZ: exclude= lists "
                r"CompressionAlgorithm\.LZMA2, which it decodes with"
            ),
        ),
    ):
        reader.read("m.bin")


@pytest.mark.parametrize(
    "method",
    [
        CompressionAlgorithm.STORED,
        CompressionAlgorithm.DEFLATE,
        CompressionAlgorithm.BZIP2,
        pytest.param(CompressionAlgorithm.DEFLATE64, marks=requires("inflate64")),
    ],
    ids=lambda m: m.name.lower(),
)
@pytest.mark.parametrize("buffered", [False, True], ids=["raw", "buffered"])
def test_an_over_reading_input_to_decompress_is_a_plugin_bug(
    clean_registry: None, tmp_path: Path, method: CompressionAlgorithm, buffered: bool
) -> None:
    """A plugin input that returns more than a read asked for is the plugin's bug on
    the codec path too: the codec's own translator (bzip2's truncation, deflate64's
    corruption) does not report it as damage."""
    register_format(_compressed_plugin(method, over_read=True, buffered=buffered))
    with (
        open_archive(
            _compressed_archive(tmp_path, _compress(method, _PLAIN))
        ) as reader,
        pytest.raises(OverReadError),
    ):
        reader.read("m.bin")


def test_decompress_second_bzip2_stream_is_corrupt(
    clean_registry: None, tmp_path: Path
) -> None:
    """A bzip2 member is one stream, as in ZIP and 7z."""
    half = len(_PLAIN) // 2
    stored = bz2.compress(_PLAIN[:half]) + bz2.compress(_PLAIN[half:])
    register_format(_compressed_plugin(CompressionAlgorithm.BZIP2))
    with (
        open_archive(_compressed_archive(tmp_path, stored)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.read("m.bin")


def test_decompress_passes_sizes_to_the_codec(
    clean_registry: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each call gets the member's sizes, which the accelerators choose by, as ZIP
    gives them per member."""
    from archivey.internal import format_adapter

    seen: list[tuple[int | None, int | None]] = []
    real = format_adapter.open_codec_stream

    def spy(*args: object, config: object, **kwargs: object) -> object:
        seen.append(
            (
                config.expected_decompressed_size,  # type: ignore[attr-defined]
                config.compressed_input_size,  # type: ignore[attr-defined]
            )
        )
        return real(*args, config=config, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(format_adapter, "open_codec_stream", spy)
    stored = _raw_deflate(_PLAIN)
    register_format(_compressed_plugin(CompressionAlgorithm.DEFLATE))
    with open_archive(_compressed_archive(tmp_path, stored)) as reader:
        assert reader.read("m.bin") == _PLAIN
    assert seen == [(len(_PLAIN), len(stored))]


def test_decompress_data_after_end_is_corrupt(
    clean_registry: None, tmp_path: Path
) -> None:
    register_format(_compressed_plugin(CompressionAlgorithm.DEFLATE))
    path = _compressed_archive(tmp_path, _raw_deflate(_PLAIN) + b"junk")
    with open_archive(path) as reader, pytest.raises(CorruptionError):
        reader.read("m.bin")


def test_decompress_xz_member_refuses_data_after_its_streams(
    clean_registry: None, tmp_path: Path
) -> None:
    """``XZ`` is the member contract, as in ZIP: bytes that are not stream padding
    after the last stream are corruption, not trailing data."""
    register_format(_compressed_plugin(CompressionAlgorithm.XZ))
    path = _compressed_archive(tmp_path, lzma.compress(_PLAIN) + b"\x00")
    with open_archive(path) as reader, pytest.raises(CorruptionError):
        reader.read("m.bin")


def test_decompress_errors_skip_the_plugin_translator(
    clean_registry: None, tmp_path: Path
) -> None:
    translated: list[Exception] = []
    register_format(
        _compressed_plugin(CompressionAlgorithm.DEFLATE, translated=translated)
    )
    path = _compressed_archive(tmp_path, b"\xff" * 64)
    with open_archive(path) as reader, pytest.raises(CorruptionError):
        reader.read("m.bin")
    assert translated == []


@pytest.mark.parametrize(
    ("method", "properties", "error"),
    [
        (CompressionAlgorithm.PPMD, None, archivey.UnsupportedFeatureError),
        (CompressionAlgorithm.LZMA, None, CorruptionError),
        (CompressionAlgorithm.LZMA2, b"\x00\x00", CorruptionError),
    ],
)
def test_decompress_refusals(
    clean_registry: None,
    tmp_path: Path,
    method: CompressionAlgorithm,
    properties: bytes | None,
    error: type[Exception],
) -> None:
    register_format(_compressed_plugin(method, properties))
    with (
        open_archive(_compressed_archive(tmp_path, b"x")) as reader,
        pytest.raises(error),
    ):
        reader.read("m.bin")


def _stream(method: StreamFormat, data: bytes) -> bytes:
    if method is StreamFormat.ZLIB:
        return zlib.compress(data)
    if method is StreamFormat.GZIP:
        import gzip

        return gzip.compress(data, mtime=0)
    if method is StreamFormat.BZIP2:
        return bz2.compress(data)
    if method is StreamFormat.XZ:
        return lzma.compress(data, format=lzma.FORMAT_XZ)
    assert method is StreamFormat.LZMA_ALONE
    return lzma.compress(data, format=lzma.FORMAT_ALONE)


@pytest.mark.parametrize(
    "method",
    [
        StreamFormat.ZLIB,
        StreamFormat.GZIP,
        StreamFormat.BZIP2,
        StreamFormat.XZ,
        StreamFormat.LZMA_ALONE,
    ],
)
def test_decompress_stream_formats(
    clean_registry: None, tmp_path: Path, method: StreamFormat
) -> None:
    register_format(_compressed_plugin(method))
    path = _compressed_archive(tmp_path, _stream(method, _PLAIN))
    with open_archive(path) as reader, reader.open("m.bin") as stream:
        assert stream.read() == _PLAIN
        assert stream.verified is archivey.types.Verification.CHECKSUM


def test_decompress_stream_format_reads_as_its_files_do(
    clean_registry: None, tmp_path: Path
) -> None:
    """Unlike a bzip2 member, a ``.bz2`` stream may hold several, as bzip2 decodes."""
    half = len(_PLAIN) // 2
    stored = bz2.compress(_PLAIN[:half]) + bz2.compress(_PLAIN[half:])
    register_format(_compressed_plugin(StreamFormat.BZIP2))
    with open_archive(_compressed_archive(tmp_path, stored)) as reader:
        assert reader.read("m.bin") == _PLAIN


def _one_stream_data(method: StreamFormat, data: bytes) -> bytes:
    if method is StreamFormat.ZSTD:
        return _compress(CompressionAlgorithm.ZSTD, data)
    if method == StreamFormat("lz4"):
        return _compress(CompressionAlgorithm("lz4"), data)
    if method == StreamFormat("br"):
        return _compress(CompressionAlgorithm("brotli"), data)
    return _stream(method, data)


# Every stream format ``one_stream=True`` takes (``_ONE_STREAM_FORMATS``).
_ONE_STREAM_PARAMS = [
    StreamFormat.ZLIB,
    StreamFormat.BZIP2,
    StreamFormat.XZ,
    StreamFormat.LZMA_ALONE,
    pytest.param(StreamFormat.ZSTD, marks=requires_zstd()),
    pytest.param(StreamFormat("lz4"), marks=requires("lz4")),
    pytest.param(StreamFormat("br"), marks=requires("brotli")),
]


def test_the_one_stream_list_is_the_tested_list() -> None:
    from archivey.internal.format_adapter import _ONE_STREAM_FORMATS

    tested = {
        p if isinstance(p, StreamFormat) else p.values[0] for p in _ONE_STREAM_PARAMS
    }
    assert tested == _ONE_STREAM_FORMATS


@pytest.mark.parametrize("tail", [b"junk", b"\x01"], ids=["junk", "one-byte"])
@pytest.mark.parametrize("method", _ONE_STREAM_PARAMS)
def test_one_stream_refuses_data_after_the_end(
    clean_registry: None, tmp_path: Path, method: StreamFormat, tail: bytes
) -> None:
    """``one_stream=True``: the data is the stream and nothing else, as a XAR member's
    is, so a byte after its end is damage, refused as after a ZIP member."""
    register_format(_compressed_plugin(method, one_stream=True))
    path = _compressed_archive(tmp_path, _one_stream_data(method, _PLAIN) + tail)
    with open_archive(path) as reader, pytest.raises(CorruptionError):
        reader.read("m.bin")


@pytest.mark.parametrize(
    "method",
    [
        StreamFormat.XZ,
        pytest.param(StreamFormat.ZSTD, marks=requires_zstd()),
        pytest.param(StreamFormat("lz4"), marks=requires("lz4")),
    ],
)
def test_one_stream_reads_the_continuations_its_format_defines(
    clean_registry: None, tmp_path: Path, method: StreamFormat
) -> None:
    """A second xz stream (after stream padding), zstd frame or LZ4 frame is part of
    the stream, as in a ZIP member: it reads."""
    half = len(_PLAIN) // 2
    padding = b"\0" * 4 if method is StreamFormat.XZ else b""
    stored = (
        _one_stream_data(method, _PLAIN[:half])
        + padding
        + _one_stream_data(method, _PLAIN[half:])
        + padding
    )
    register_format(_compressed_plugin(method, one_stream=True))
    with open_archive(_compressed_archive(tmp_path, stored)) as reader:
        assert reader.read("m.bin") == _PLAIN


@pytest.mark.parametrize("method", [StreamFormat.BZIP2, StreamFormat.LZMA_ALONE])
def test_one_stream_ends_at_the_first_bzip2_or_lzma_stream(
    clean_registry: None, tmp_path: Path, method: StreamFormat
) -> None:
    """Under ``one_stream=True`` a second stream is data after the end: a ``.bz2``
    file reads on into it, a member's data does not."""
    half = len(_PLAIN) // 2
    stored = _stream(method, _PLAIN[:half]) + _stream(method, _PLAIN[half:])
    register_format(_compressed_plugin(method, one_stream=True))
    with (
        open_archive(_compressed_archive(tmp_path, stored)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.read("m.bin")


def test_one_stream_reads_a_whole_stream(clean_registry: None, tmp_path: Path) -> None:
    register_format(_compressed_plugin(StreamFormat.ZLIB, one_stream=True))
    path = _compressed_archive(tmp_path, _stream(StreamFormat.ZLIB, _PLAIN))
    with open_archive(path) as reader:
        assert reader.read("m.bin") == _PLAIN
        assert not reader.diagnostics.counts


@pytest.mark.parametrize(
    "method", [StreamFormat.GZIP, StreamFormat("one-stream-test")], ids=["gz", "plugin"]
)
def test_one_stream_refuses_a_format_it_cannot_hold_to_it(
    clean_registry: None, tmp_path: Path, method: StreamFormat
) -> None:
    """gzip's decoders skip what follows its last member, and a registered codec
    promises nothing about it, so either is refused before any byte is decoded, not
    read leniently."""
    register_format(_compressed_plugin(method, one_stream=True))
    path = _compressed_archive(tmp_path, _stream(StreamFormat.GZIP, _PLAIN) + b"junk")
    with (
        open_archive(path) as reader,
        pytest.raises(archivey.UnsupportedFeatureError, match="one_stream"),
    ):
        reader.read("m.bin")


@pytest.mark.parametrize(
    "method", [StreamFormat.ZLIB, StreamFormat.GZIP, StreamFormat.XZ]
)
def test_decompress_stream_format_reports_data_after_end(
    clean_registry: None, tmp_path: Path, method: StreamFormat
) -> None:
    """As for a file of that format: reported, and raised only under a strict policy."""
    register_format(_compressed_plugin(method))
    path = _compressed_archive(tmp_path, _stream(method, _PLAIN) + b"junk")
    with open_archive(path) as reader:
        assert reader.read("m.bin") == _PLAIN
        assert reader.diagnostics.counts == {DiagnosticCode.ARCHIVE_TRAILING_DATA: 1}
    strict = archivey.ArchiveyConfig(diagnostic_policy=archivey.DiagnosticPolicy.STRICT)
    with (
        open_archive(path, config=strict) as reader,
        pytest.raises(archivey.ArchiveyError),
    ):
        reader.read("m.bin")


class _Trickle(io.RawIOBase):
    """A raw stream that returns at most 7 bytes a read, as ``io.RawIOBase`` may."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        chunk = self._data.read(min(len(buffer), 7))
        buffer[: len(chunk)] = chunk
        return len(chunk)


@pytest.mark.parametrize("wrap", [lambda stream: stream, buffered_stream])
def test_a_raw_stream_reads_whole_lengths(
    clean_registry: None, tmp_path: Path, wrap: Callable[[_Trickle], BinaryIO]
) -> None:
    """A plugin's stream may return short reads, as an ``io.RawIOBase`` may: the
    member stream still returns what ``read(n)`` asks for, and closing it closes the
    plugin's stream."""
    opened: list[_Trickle] = []

    class TrickleReader(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, length = locator
            opened.append(_Trickle(self._source.read_at(offset, length)))
            return MemberData(wrap(opened[-1]))

    class TrickleHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return TrickleReader(source, context)

    register_format(TrickleHandler)
    path = _compressed_archive(tmp_path, _PLAIN)
    with open_archive(path) as reader, reader.open("m.bin") as stream:
        assert stream.read(1000) == _PLAIN[:1000]
        assert stream.read() == _PLAIN[1000:]
    assert opened[0].closed


def test_only_streams_that_may_read_short_are_wrapped() -> None:
    """A buffered stream and archivey's own streams already return whole reads."""
    from archivey.internal import format_adapter
    from archivey.internal.streams.streamtools import SharedSource

    assert format_adapter._reads_full(io.BytesIO())
    with SharedSource(io.BytesIO(b"abc")).view(0, 3) as view:
        assert format_adapter._reads_full(view)
    assert not format_adapter._reads_full(_Trickle(b""))


def test_block_stream_decodes_only_the_blocks_it_reads() -> None:
    data = bytes(range(256)) * 40  # 10240 bytes: two blocks of 4096 and one of 2048
    decoded: list[int] = []

    def read_block(index: int) -> bytes:
        decoded.append(index)
        return data[index * 4096 : (index + 1) * 4096]

    stream = block_stream(len(data), 4096, read_block)
    assert stream.read(10) == data[:10]
    stream.seek(9000)
    assert stream.read(5000) == data[9000:]
    assert decoded == [0, 2]
    stream.seek(4000)
    assert stream.read(200) == data[4000:4200]  # across a block boundary
    assert decoded == [0, 2, 0, 1]
    assert stream.read(0) == b""
    assert stream.seek(0, io.SEEK_END) == len(data)
    assert stream.read() == b""


def test_block_stream_refuses_a_block_of_the_wrong_length() -> None:
    stream = block_stream(5000, 4096, lambda index: bytes(4096))
    stream.read(4096)
    with pytest.raises(CorruptionError, match="block 1 holds 4096 bytes, not the 904"):
        stream.read()


def test_block_stream_reads_a_block_stream_no_further_than_it_needs() -> None:
    read_sizes: list[int] = []

    class Endless(io.RawIOBase):
        """A block that decodes to far more than the block: a bomb."""

        def readable(self) -> bool:
            return True

        def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
            read_sizes.append(len(buffer))
            buffer[:] = bytes(len(buffer))
            return len(buffer)

    stream = block_stream(
        8192, 4096, lambda index: io.BufferedReader(Endless(), buffer_size=4096)
    )
    with pytest.raises(CorruptionError, match="block 0 holds 4097 bytes, not the 4096"):
        stream.read()
    assert sum(read_sizes) <= 8192  # a buffer fill or two, not the whole bomb


def test_block_stream_takes_a_stream_per_block() -> None:
    data = bytes(range(256)) * 20
    stream = block_stream(
        len(data),
        1024,
        lambda index: io.BytesIO(data[index * 1024 : (index + 1) * 1024]),
    )
    assert stream.read() == data


def test_block_stream_asks_a_short_block_stream_again() -> None:
    """A block stream that stops each read early, as an io.RawIOBase may, is read to
    the block's end, not taken as a short block."""

    class Shorting(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            self._data = io.BytesIO(data)

        def readable(self) -> bool:
            return True

        def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
            chunk = self._data.read(min(len(buffer), 100))
            buffer[: len(chunk)] = chunk
            return len(chunk)

    data = bytes(range(256)) * 16
    assert block_stream(len(data), 4096, lambda index: Shorting(data)).read() == data


def _spy_hints(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    from archivey.internal.source import ArchiveSource

    hints: list[tuple[int, int]] = []
    original = ArchiveSource.will_read

    def spy(self: ArchiveSource, start: int, end: int) -> None:
        hints.append((start, end))
        original(self, start, end)

    monkeypatch.setattr(ArchiveSource, "will_read", spy)
    return hints


def test_a_view_as_member_data_hints_its_span(
    clean_registry: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ToyReader`` returns a view and no ranges: archivey hints the view's span.
    Ranges the plugin gives win over it."""

    class Declared(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            return super().open_member(member, locator)._replace(ranges=((1, 2),))

    _plugin_with("viewhint")
    _plugin_with("declhint", reader=Declared)
    data = build_toya(_ENTRIES)
    payload = _ENTRIES[2][2]
    start = data.index(payload)
    hints = _spy_hints(monkeypatch)
    with open_archive(_write(tmp_path, data, "t.viewhint")) as reader:
        reader.members()
        hints.clear()
        assert reader.read("b.bin") == payload
    assert hints == [(start, start + len(payload))]
    with open_archive(_write(tmp_path, data, "t.declhint")) as reader:
        reader.members()
        hints.clear()
        assert reader.read("b.bin") == payload
    assert hints == [(1, 2)]


def test_a_block_stream_hints_each_view_block_as_it_reads_it(
    clean_registry: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Blocks(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, size = locator
            return MemberData(
                block_stream(
                    size,
                    256,
                    lambda i: self._source.view(
                        offset + i * 256, min(256, size - i * 256)
                    ),
                )
            )

    _plugin_with("blockhint", reader=Blocks)
    data = build_toya(_ENTRIES)
    payload = _ENTRIES[2][2]  # 1024 bytes: four blocks
    start = data.index(payload)
    hints = _spy_hints(monkeypatch)
    with open_archive(_write(tmp_path, data, "t.blockhint")) as reader:
        reader.members()
        hints.clear()
        assert reader.read("b.bin") == payload
    assert hints == [(start + i * 256, start + (i + 1) * 256) for i in range(4)]


def test_a_block_stream_hints_each_decoded_block_as_it_reads_it(
    clean_registry: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each block a decoder over a view: the hint is the block's compressed span."""
    payload = _ENTRIES[2][2]
    packed: list[bytes] = []
    for i in range(4):
        squeeze = zlib.compressobj(wbits=-15)
        packed.append(squeeze.compress(payload[i * 256 : (i + 1) * 256]))
        packed[-1] += squeeze.flush()
    starts = [sum(len(b) for b in packed[:i]) for i in range(5)]

    class Decoded(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, size = locator
            return MemberData(
                block_stream(
                    size,
                    256,
                    lambda i: self._context.decompress(
                        self._source.view(offset + starts[i], len(packed[i])),
                        CompressionAlgorithm.DEFLATE,
                        size=256,
                    ),
                )
            )

    _plugin_with("decodedhint", reader=Decoded)
    stored = b"".join(packed)
    entries = [*_ENTRIES[:2], ("b.bin", MemberType.FILE, stored)]
    data = build_toya(entries, sizes={2: len(payload)}, crcs={2: zlib.crc32(payload)})
    base = data.index(stored)
    hints = _spy_hints(monkeypatch)
    with open_archive(_write(tmp_path, data, "t.decodedhint")) as reader:
        reader.members()
        hints.clear()
        assert reader.read("b.bin") == payload
    assert hints == [(base + starts[i], base + starts[i + 1]) for i in range(4)]


def test_read_exact_raises_truncated_at_the_end(
    clean_registry: None, tmp_path: Path
) -> None:
    seen: list[bytes] = []

    class ExactReader(ToyReader):
        def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
            super().__init__(source, context)
            seen.append(source.read_exact(0, 8))
            source.read_exact(len(_MAGIC), 1 << 20)

    class ExactHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return ExactReader(source, context)

    register_format(ExactHandler)
    with pytest.raises(TruncatedError, match="archive ends") as info:
        open_archive(_write(tmp_path, build_toya(_ENTRIES)))
    assert seen == [_MAGIC]
    assert info.value.archive_name is not None


def test_a_probe_that_raises_is_no_match(clean_registry: None) -> None:
    """One plugin's broken probe must not change how unrelated input fails."""

    class BrokenProbe(ToyHandler):
        magic = ()
        probe = staticmethod(
            lambda prefix: struct.unpack("<I", prefix[100:104])[0] == 1
        )

    register_format(BrokenProbe)
    with pytest.raises(archivey.FormatDetectionError):
        archivey.open_stream(io.BytesIO(b"hello world, short"))


def test_a_probe_out_of_memory_propagates(clean_registry: None) -> None:
    """Only the probe's own parsing errors count as no match."""

    def probe(prefix: bytes) -> DetectionConfidence:
        raise MemoryError

    class Starved(ToyHandler):
        magic = ()

    Starved.probe = staticmethod(probe)  # type: ignore[assignment]
    register_format(Starved)
    with pytest.raises(MemoryError):
        archivey.open_stream(io.BytesIO(b"hello world, short"))


def test_a_raising_probe_warns_once(
    clean_registry: None, caplog: pytest.LogCaptureFixture
) -> None:
    class BrokenProbe(ToyHandler):
        magic = ()
        probe = staticmethod(
            lambda prefix: struct.unpack("<I", prefix[100:104])[0] == 1
        )

    register_format(BrokenProbe)
    with caplog.at_level(logging.DEBUG, logger="archivey.detection"):
        for _ in range(2):
            with pytest.raises(archivey.FormatDetectionError):
                archivey.open_stream(io.BytesIO(b"hello world, short"))
    levels = [r.levelno for r in caplog.records if "plugin probe" in r.getMessage()]
    assert levels == [logging.WARNING, logging.DEBUG]


@dataclasses.dataclass
class _StatefulProbe:
    """A callable probe object with state: a dataclass, so unhashable."""

    offset: int

    def __call__(self, prefix: bytes) -> DetectionConfidence:
        value = struct.unpack("<I", prefix[self.offset : self.offset + 4])[0]
        return (
            DetectionConfidence.PROBABLE if value == 1 else DetectionConfidence.REJECTED
        )


def test_a_raising_unhashable_probe_is_no_match(
    clean_registry: None, caplog: pytest.LogCaptureFixture
) -> None:
    # The test's point: a probe the adapter cannot hash.
    with pytest.raises(TypeError):
        hash(_StatefulProbe(100))

    class ObjectProbe(ToyHandler):
        magic = ()
        probe = _StatefulProbe(100)

    register_format(ObjectProbe)
    with caplog.at_level(logging.DEBUG, logger="archivey.detection"):
        for _ in range(2):
            with pytest.raises(archivey.FormatDetectionError):
                archivey.open_stream(io.BytesIO(b"hello world, short"))
    levels = [r.levelno for r in caplog.records if "plugin probe" in r.getMessage()]
    assert levels == [logging.WARNING, logging.DEBUG]


def test_bounded_is_inferred_for_a_view_or_block_stream_within_the_size(
    clean_registry: None, tmp_path: Path
) -> None:
    from archivey.internal import format_adapter
    from archivey.internal.streams.streamtools import SharedSource

    with SharedSource(io.BytesIO(b"abcdef")).view(0, 4) as view:
        assert format_adapter._bounded(view, 4)
        assert format_adapter._bounded(view, 5)
        assert not format_adapter._bounded(view, 3)
        assert not format_adapter._bounded(view, None)
    assert format_adapter._bounded(block_stream(10, 4, lambda i: b""), 10)
    assert not format_adapter._bounded(io.BytesIO(b"abcd"), 4)


@pytest.mark.parametrize("copy", [False, True], ids=["view", "copied"])
def test_an_inferred_bound_reaches_the_member_stream(
    clean_registry: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    copy: bool,
) -> None:
    """A view the plugin returns is opened as bounded without the plugin saying so,
    and a stream archivey cannot size is not."""
    from archivey.internal.base_reader import BaseArchiveReader

    seen: list[bool] = []
    original = BaseArchiveReader._member_parts

    def spy(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen.append(kwargs.get("bounded", False))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(BaseArchiveReader, "_member_parts", spy)

    class Copying(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            with super().open_member(member, locator).stream as view:
                return MemberData(io.BytesIO(view.read()))

    class CopyingHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return Copying(source, context)

    register_format(CopyingHandler if copy else ToyHandler)
    with open_archive(_write(tmp_path, build_toya(_ENTRIES))) as reader:
        assert reader.read("b.bin") == bytes(range(256)) * 4
    assert seen == [not copy]


def test_buffered_stream_keeps_a_buffered_stream_and_refuses_others() -> None:
    buffered = io.BytesIO(b"x")
    assert buffered_stream(buffered) is buffered
    with pytest.raises(TypeError, match="RawIOBase"):
        buffered_stream(object())  # type: ignore[arg-type]


def test_translate_exception_mid_read(clean_registry: None, tmp_path: Path) -> None:
    class FailingStream(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def readinto(self, buffer: object) -> int:
            raise ValueError("library failed mid-read")

    class FailingReader(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            return MemberData(FailingStream())  # type: ignore[arg-type]

        def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
            if isinstance(exc, ValueError):
                return CorruptionError(str(exc))
            return None

    class FailingHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return FailingReader(source, context)

    register_format(FailingHandler)
    path = _write(tmp_path, build_toya(_ENTRIES))
    with (
        open_archive(path) as reader,
        pytest.raises(CorruptionError, match="mid-read") as info,
    ):
        reader.read("docs/a.txt")
    assert info.value.member_name == "docs/a.txt"


# ── Seekable members over a plugin stream that reads forward only ───────────────────


class _ForwardOnly(io.RawIOBase):
    def __init__(self, data: bytes, opened: list[int]) -> None:
        self._data = io.BytesIO(data)
        opened.append(1)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        chunk = self._data.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)


def _forward_only_plugin(
    opened: list[int], *, listed_size: bool = True
) -> type[IndexedFormatHandler]:
    class ForwardOnlyReader(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                if not listed_size and record.member.is_file:
                    record.member.size = None
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, size = locator
            return MemberData(
                _ForwardOnly(self._source.read_at(offset, size), opened)  # type: ignore[arg-type]
            )

    class ForwardOnlyHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return ForwardOnlyReader(source, context)

    return ForwardOnlyHandler


def test_seekable_member_over_forward_only_stream(
    clean_registry: None, tmp_path: Path
) -> None:
    opened: list[int] = []
    register_format(_forward_only_plugin(opened))
    data = bytes(range(256)) * 4
    path = _write(tmp_path, build_toya(_ENTRIES))
    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open("b.bin") as stream,
    ):
        assert stream.seekable()
        stream.seek(500)
        assert stream.read(4) == data[500:504]
        assert len(opened) == 1  # a forward seek reads through
        stream.seek(10)
        assert stream.read(4) == data[10:14]
        assert len(opened) == 2  # a backward seek opens the member again
        stream.seek(0)
        assert stream.read() == data
        assert stream.verified is archivey.types.Verification.CHECKSUM


def test_forward_only_stream_without_seekable_members(
    clean_registry: None, tmp_path: Path
) -> None:
    register_format(_forward_only_plugin([]))
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path) as reader, reader.open("b.bin") as stream:
        assert not stream.seekable()


# ── Digests archivey computes with a hasher the plugin supplies ─────────────────────


class _Sum16:
    """A checksum archivey has no hasher for: the byte sum modulo 2¹⁶."""

    def __init__(self) -> None:
        self._value = 0

    def update(self, data: bytes, /) -> None:
        self._value = (self._value + sum(data)) & 0xFFFF

    def digest(self) -> bytes:
        return self._value.to_bytes(2, "little")


def _sum16(data: bytes) -> bytes:
    hasher = _Sum16()
    hasher.update(data)
    return hasher.digest()


def _digest_plugin(digests: dict[str, MemberDigest]) -> type[IndexedFormatHandler]:
    """TOYA with no CRC-32 in the listing: only ``digests`` (by member name) checks."""

    class DigestReader(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes = {}
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, size = locator
            return MemberData(
                self._source.view(offset, size), digests=(digests[member.name],)
            )

    class DigestHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return DigestReader(source, context)

    return DigestHandler


@pytest.mark.parametrize(
    ("make", "name"),
    [
        (
            lambda data: MemberDigest(
                "sha1", hashlib.sha1(data).digest(), hashlib.sha1
            ),
            "sha1",
        ),
        (lambda data: MemberDigest("sum16", _sum16(data), _Sum16), "sum16"),
    ],
)
def test_member_digest_checked(
    clean_registry: None, tmp_path: Path, make: object, name: str
) -> None:
    data = bytes(range(256)) * 4
    good = make(data)  # type: ignore[operator]
    register_format(_digest_plugin({"b.bin": good}))
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path) as reader, reader.open("b.bin") as stream:
        assert stream.read() == data
        assert stream.verified is archivey.types.Verification.CHECKSUM


def test_member_digest_mismatch_raises(clean_registry: None, tmp_path: Path) -> None:
    bad = MemberDigest("sha1", bytes(20), hashlib.sha1)
    register_format(_digest_plugin({"b.bin": bad}))
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path) as reader, pytest.raises(CorruptionError, match="sha1"):
        reader.read("b.bin")


def test_member_digest_across_seeks(clean_registry: None, tmp_path: Path) -> None:
    data = bytes(range(256)) * 4
    register_format(
        _digest_plugin({"b.bin": MemberDigest("sum16", _sum16(data), _Sum16)})
    )
    path = _write(tmp_path, build_toya(_ENTRIES))
    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open("b.bin") as stream,
    ):
        stream.read(300)
        stream.seek(100)  # bytes read again are not fed to the hasher twice
        assert stream.read() == data[100:]
        assert stream.verified is archivey.types.Verification.CHECKSUM


def test_seekable_member_with_no_listed_size(
    clean_registry: None, tmp_path: Path
) -> None:
    opened: list[int] = []
    register_format(_forward_only_plugin(opened, listed_size=False))
    data = bytes(range(256)) * 4
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path, seekable_members=True) as reader:
        assert reader.get("b.bin").size is None
        with reader.open("b.bin") as stream:
            assert stream.seekable()
            assert stream.seek(-4, io.SEEK_END) == len(data) - 4
            assert stream.read() == data[-4:]
            stream.seek(10)
            assert stream.read(4) == data[10:14]
            stream.seek(0)
            assert stream.read() == data
            assert stream.verified is archivey.types.Verification.CHECKSUM


@pytest.mark.parametrize(
    ("digests", "match"),
    [
        (
            (MemberDigest("crc16", b"\x12\x34"),),
            "which archivey does not compute, with no hasher",
        ),
        (
            (
                MemberDigest("sha1", b"x", hashlib.sha1),
                MemberDigest("SHA1", b"y", hashlib.sha1),
            ),
            "another digest of the member uses",
        ),
    ],
)
def test_a_refused_member_digest_closes_the_stream(
    clean_registry: None,
    tmp_path: Path,
    digests: tuple[MemberDigest, ...],
    match: str,
) -> None:
    """A repeated name, or a name archivey cannot compute with no hasher, is refused,
    and the refused member's stream is closed. The reader translates broadly, so a
    refusal inside the error boundary would come out as ``CorruptionError``."""
    opened: list[BinaryIO] = []

    class Refused(_BroadTranslator):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            stream = self._source.view(*locator)
            opened.append(stream)
            return MemberData(stream, digests=digests)

    _plugin_with("refused", reader=Refused)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.refused")
    with open_archive(path) as reader, pytest.raises(PluginError, match=match):
        reader.read("docs/a.txt")
    assert opened
    assert opened[0].closed


def test_a_hashalgorithm_name_uses_archiveys_hasher(
    clean_registry: None, tmp_path: Path
) -> None:
    """For ``"crc32"`` archivey computes the CRC itself; a ``new`` is not called."""

    def never() -> hashlib._Hash:
        raise AssertionError("archivey computes crc32 itself")

    class OwnCrc(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                record.member.hashes = {}
                yield record

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            data = super().open_member(member, locator)
            crc = zlib.crc32(b"alpha\n").to_bytes(4)
            return MemberData(data.stream, digests=(MemberDigest("crc32", crc, never),))

    _plugin_with("owncrc", reader=OwnCrc)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.owncrc")
    with open_archive(path) as reader, reader.open("docs/a.txt") as stream:
        assert stream.read() == b"alpha\n"
        assert stream.verified is archivey.types.Verification.CHECKSUM


def test_member_stream_is_closed_when_a_hasher_factory_fails(
    clean_registry: None, tmp_path: Path
) -> None:
    opened: list[BinaryIO] = []

    def no_hasher() -> hashlib._Hash:
        raise ValueError("unsupported hash type crc16")

    class FailingFactory(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            stream = self._source.view(*locator)
            opened.append(stream)
            return MemberData(
                stream, digests=(MemberDigest("crc16", b"\x12\x34", no_hasher),)
            )

    _plugin_with("nohasher", reader=FailingFactory)
    path = _write(tmp_path, build_toya(_ENTRIES), "t.nohasher")
    with open_archive(path) as reader, pytest.raises(ValueError, match="crc16"):
        reader.read("docs/a.txt")
    assert opened
    assert opened[0].closed


# ── Reports, config and the plugin-level translator ─────────────────────────────────


def _reporting_plugin(
    report: Callable[[ReaderContext, ArchiveMember], None],
) -> type[IndexedFormatHandler]:
    """TOYA whose reader calls ``report(context, member)`` on ``docs/a.txt``."""

    class ReportingReader(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                if record.member.name == "docs/a.txt":
                    report(self._context, record.member)
                yield record

    class ReportingHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return ReportingReader(source, context)

    return ReportingHandler


def test_report_fills_archive_and_member(clean_registry: None, tmp_path: Path) -> None:
    def report(context: ReaderContext, member: ArchiveMember) -> None:
        context.report(
            DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
            "bad date",
            MemberTimestampContext(
                member_name=member.name,
                field="modified",
                source="toya",
                value_repr="0",
            ),
            member=member,
        )

    register_format(_reporting_plugin(report))
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path) as reader:
        member = reader.get("docs/a.txt")
        (found,) = member.diagnostics
        assert found.code is DiagnosticCode.MEMBER_TIMESTAMP_INVALID
        assert found.context.archive_name is not None
        assert found.context.member_id == member.member_id == 1  # type: ignore[union-attr]


def test_report_refuses_a_mismatched_context(
    clean_registry: None, tmp_path: Path
) -> None:
    def report(context: ReaderContext, member: ArchiveMember) -> None:
        context.report(
            DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
            "wrong context",
            SymlinkTargetContext(member_name=member.name, reason="x"),
        )

    register_format(_reporting_plugin(report))
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path) as reader, pytest.raises(PluginError):
        reader.members()


def test_link_target_unavailable(clean_registry: None, tmp_path: Path) -> None:
    def report(context: ReaderContext, member: ArchiveMember) -> None:
        context.link_target_unavailable(
            member,
            reason="target_record_malformed",
            message="lost",
            target_in_archive=True,
        )
        with pytest.raises(PluginError):
            context.report(
                DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE,
                "lost",
                SymlinkTargetContext(member_name=member.name, reason="x"),
            )

    register_format(_reporting_plugin(report))
    path = _write(tmp_path, build_toya(_ENTRIES))
    with open_archive(path) as reader:
        member = reader.get("docs/a.txt")
        assert member.link_target is None
        assert [d.code for d in member.diagnostics] == [
            DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE
        ]


def test_context_config_is_the_callers(clean_registry: None, tmp_path: Path) -> None:
    seen: list[archivey.ArchiveyConfig] = []

    def report(context: ReaderContext, member: ArchiveMember) -> None:
        seen.append(context.config)

    register_format(_reporting_plugin(report))
    config = archivey.ArchiveyConfig()
    with open_archive(_write(tmp_path, build_toya(_ENTRIES)), config=config) as reader:
        reader.members()
    assert seen == [config]


def test_plugin_translates_errors_from_open(
    clean_registry: None, tmp_path: Path
) -> None:
    class FailingOpenHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            raise ValueError("bad header")

        def translate_exception(self, exc: Exception) -> archivey.ArchiveyError | None:
            if isinstance(exc, ValueError):
                return CorruptionError(str(exc))
            return None

    register_format(FailingOpenHandler)
    with pytest.raises(CorruptionError, match="bad header"):
        open_archive(_write(tmp_path, build_toya(_ENTRIES)))


# ── MemberData.bounded ─────────────────────────────────────────────────────────────


class _CountingReads(io.BytesIO):
    def __init__(self, data: bytes, reads: list[int]) -> None:
        super().__init__(data)
        self._reads = reads

    def read(self, n: int | None = -1, /) -> bytes:
        data = super().read(n)
        self._reads.append(len(data))
        return data


def _bounded_plugin(
    reads: list[int], *, bounded: bool, extra: bytes = b"", cut: int = 0
) -> type[IndexedFormatHandler]:
    class BoundedReader(ToyReader):
        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            offset, size = locator
            data = self._source.read_at(offset, size - cut) + extra
            return MemberData(_CountingReads(data, reads), bounded=bounded)  # type: ignore[arg-type]

    class BoundedHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return BoundedReader(source, context)

    return BoundedHandler


@pytest.mark.parametrize("bounded", [False, True])
def test_bounded_skips_the_read_past_the_end(
    clean_registry: None, tmp_path: Path, bounded: bool
) -> None:
    reads: list[int] = []
    register_format(_bounded_plugin(reads, bounded=bounded))
    with open_archive(_write(tmp_path, build_toya(_ENTRIES))) as reader:
        assert reader.read("b.bin") == bytes(range(256)) * 4
    # Without the promise archivey reads once more at the end, to look for extra data.
    assert reads.count(0) == (0 if bounded else 1)


def test_bounded_short_stream_is_truncated(
    clean_registry: None, tmp_path: Path
) -> None:
    register_format(_bounded_plugin([], bounded=True, cut=10))
    with (
        open_archive(_write(tmp_path, build_toya(_ENTRIES))) as reader,
        pytest.raises(TruncatedError),
    ):
        reader.read("b.bin")


def test_bounded_long_stream_is_cut_at_the_size(
    clean_registry: None, tmp_path: Path
) -> None:
    """A broken promise loses the over-run check, but never hands over the extra."""
    register_format(_bounded_plugin([], bounded=True, extra=b"EXTRA"))
    with open_archive(_write(tmp_path, build_toya(_ENTRIES))) as reader:
        assert reader.read("b.bin") == bytes(range(256)) * 4


def _report_on_every_member(context: ReaderContext, member: ArchiveMember) -> None:
    context.report(
        DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
        f"bad date for {member.name}",
        MemberTimestampContext(
            member_name=member.name, field="modified", source="toya", value_repr="0"
        ),
        member=member,
    )


class _ReportingWhileListing(ToyReader):
    """Reports on each member before yielding it, under the name the archive
    stores."""

    def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
        for record in super().iter_members():
            _report_on_every_member(self._context, record.member)
            yield record


def test_a_report_made_while_listing_names_the_listed_member(
    clean_registry: None, tmp_path: Path
) -> None:
    """A reader reports with the name as stored; archivey sends the report once the
    member is yielded, with the normalized name as ``member_name``, and reports the
    name's change once. The message stays as the reader wrote it."""
    _plugin_with("reportlist", reader=_ReportingWhileListing)
    data = build_toya(
        [("./a//b.txt", MemberType.FILE, b"b"), ("d", MemberType.DIRECTORY, b"")]
    )
    with open_archive(_write(tmp_path, data, "t.reportlist")) as reader:
        members = reader.members()
        assert [m.name for m in members] == ["a/b.txt", "d/"]
        (dated, normalized) = members[0].diagnostics
        assert dated.code is DiagnosticCode.MEMBER_TIMESTAMP_INVALID
        assert dated.context.member_name == "a/b.txt"  # type: ignore[union-attr]
        assert dated.context.member_id == members[0].member_id  # type: ignore[union-attr]
        assert dated.message == "bad date for ./a//b.txt"
        assert normalized.code is DiagnosticCode.MEMBER_NAME_NORMALIZED
        (dir_dated,) = members[1].diagnostics
        assert dir_dated.context.member_name == "d/"  # type: ignore[union-attr]
        # A directory's trailing slash is not a reported change.
        counts = reader.diagnostics.counts
        assert counts.get(archivey.DiagnosticCode.MEMBER_NAME_NORMALIZED) == 1


def test_a_report_made_while_listing_raises_under_the_policy(
    clean_registry: None, tmp_path: Path
) -> None:
    """A held report still raises where the caller's policy says so: from the
    listing, before the member is handed over."""
    _plugin_with("reportraise", reader=_ReportingWhileListing)
    data = build_toya([("./a//b.txt", MemberType.FILE, b"b")])
    config = archivey.ArchiveyConfig(
        diagnostic_policy=archivey.DiagnosticPolicy(
            raise_on={DiagnosticCode.MEMBER_TIMESTAMP_INVALID}
        )
    )
    path = _write(tmp_path, data, "t.reportraise")
    with (
        open_archive(path, config=config) as reader,
        pytest.raises(archivey.exceptions.DiagnosticRaisedError, match="bad date"),
    ):
        reader.members()


def test_a_report_on_a_member_never_yielded_is_sent(
    clean_registry: None, tmp_path: Path
) -> None:
    """A member the reader reports on and then drops was never named by archivey:
    its report is sent when the walk ends, under the reader's name."""

    class Dropping(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                _report_on_every_member(self._context, record.member)
                if record.member.name != "./dropped":
                    yield record

    _plugin_with("reportdrop", reader=Dropping)
    data = build_toya(
        [("./dropped", MemberType.FILE, b"x"), ("kept", MemberType.FILE, b"y")]
    )
    with open_archive(_write(tmp_path, data, "t.reportdrop")) as reader:
        assert [m.name for m in reader.members()] == ["kept"]
        (kept,) = reader.members()
        pairs = [
            (d.context.member_name, d.context.member_id)  # type: ignore[union-attr]
            for d in reader.diagnostics.retained
            if d.code is DiagnosticCode.MEMBER_TIMESTAMP_INVALID
        ]
        # archivey listed no member "./dropped", so its report names no member id.
        assert sorted(pairs, key=str) == [("./dropped", None), ("kept", kept.member_id)]


def test_a_list_from_iter_members_gives_each_report_its_member_id(
    clean_registry: None, tmp_path: Path
) -> None:
    """``iter_members`` may build its whole list before archivey takes the first
    record: a report, and a link target reported unavailable, made then still carry
    the id of the member they are on. Fails with ``link_target_unavailable`` taking
    the id when it is called."""

    class Listing(ToyReader):
        def iter_members(  # type: ignore[override]
            self,
        ) -> list[MemberRecord[tuple[int, int]]]:
            records = list(super().iter_members())
            for record in records:
                member = record.member
                _report_on_every_member(self._context, member)
                if member.name == "sym":
                    member.type = MemberType.SYMLINK
                    member.size = None
                    self._context.link_target_unavailable(
                        member,
                        reason="damaged",
                        message="no target",
                        target_in_archive=True,
                    )
            return records

    _plugin_with("reportlistall", reader=Listing)
    data = build_toya(
        [
            ("a", MemberType.FILE, b"a"),
            ("b", MemberType.FILE, b"b"),
            ("sym", MemberType.FILE, b""),
        ]
    )
    with open_archive(_write(tmp_path, data, "t.reportlistall")) as reader:
        sym = reader.get("sym")
        ids = {
            d.code: d.context.member_id  # type: ignore[union-attr]
            for d in sym.diagnostics
        }
    assert ids == {
        DiagnosticCode.MEMBER_TIMESTAMP_INVALID: sym.member_id,
        DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE: sym.member_id,
    }


def test_a_hard_link_target_is_normalized_as_names_are(
    clean_registry: None, tmp_path: Path
) -> None:
    """A reader hands a hard link's target over as stored; archivey normalizes it
    the way it normalizes the name it names, so the link resolves."""

    class Linking(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                member = record.member
                if member.name == "link":
                    member.type = MemberType.HARDLINK
                    member.link_target = "./a//b.txt"
                    member.size = None
                yield record

    _plugin_with("hardlinks", reader=Linking)
    data = build_toya(
        [("./a//b.txt", MemberType.FILE, b"b"), ("link", MemberType.FILE, b"")]
    )
    with open_archive(_write(tmp_path, data, "t.hardlinks")) as reader:
        link = reader.get("link")
        assert link.link_target == "a/b.txt"
        assert reader.read("link") == b"b"


def test_a_hard_link_target_ending_in_slash_keeps_naming_a_directory(
    clean_registry: None, tmp_path: Path
) -> None:
    """A plugin's ``./a/b.txt/`` target lists as ``a/b.txt/`` and does not resolve to
    the file ``a/b.txt``, as in a built-in format."""

    class Linking(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                member = record.member
                if member.name == "link":
                    member.type = MemberType.HARDLINK
                    member.link_target = "./a/b.txt/"
                    member.size = None
                yield record

    _plugin_with("hardlinks", reader=Linking)
    data = build_toya(
        [("a/b.txt", MemberType.FILE, b"b"), ("link", MemberType.FILE, b"")]
    )
    with open_archive(_write(tmp_path, data, "t.hardlinks")) as reader:
        link = reader.get("link")
        assert link.link_target == "a/b.txt/"
        assert link.link_target_member is None


def test_a_directory_with_data_is_reported(
    clean_registry: None, tmp_path: Path
) -> None:
    """A directory listed with a size keeps it, and is reported as for a built-in
    format."""

    class SizedDirectories(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                if record.member.type is MemberType.DIRECTORY:
                    record.member.size = record.locator[1]
                yield record

    _plugin_with("sizeddir", reader=SizedDirectories)
    data = build_toya(
        [("d", MemberType.DIRECTORY, b"junk"), ("f", MemberType.FILE, b"ok")]
    )
    with open_archive(_write(tmp_path, data, "t.sizeddir")) as reader:
        members = reader.members()
        assert [(m.name, m.type, m.size) for m in members] == [
            ("d/", MemberType.DIRECTORY, 4),
            ("f", MemberType.FILE, 2),
        ]
        reader.members()
        counts = reader.diagnostics.counts
        assert counts[archivey.DiagnosticCode.MEMBER_DATA_IGNORED] == 1
        assert reader.read("d/") == b"junk"


def test_read_struct_unpacks_and_raises_truncated(
    clean_registry: None, tmp_path: Path
) -> None:
    seen: list[tuple[object, ...]] = []

    class StructReader(ToyReader):
        def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
            super().__init__(source, context)
            seen.append(source.read_struct(len(_MAGIC), "<I"))
            seen.append(source.read_struct(0, struct.Struct("<8s")))
            end = source.size
            assert end is not None
            source.read_struct(end - 4, "<Q")

    class StructHandler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return StructReader(source, context)

    register_format(StructHandler)
    with pytest.raises(TruncatedError, match="archive ends 4 bytes into the 8"):
        open_archive(_write(tmp_path, build_toya(_ENTRIES)))
    assert seen == [(len(_ENTRIES),), (_MAGIC,)]


class _HoldingToyReader(ToyReader):
    """Holds each directory until the end of the index, as an indexed reader that
    must see later records to finish a member does."""

    def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
        held: list[MemberRecord[tuple[int, int]]] = []
        for record in super().iter_members():
            if record.member.type is MemberType.DIRECTORY:
                self._context.hold(record.member, reason="toy directories")
                held.append(record)
                continue
            yield record
        yield from held


class _HoldingToyHandler(ToyHandler):
    def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
        return _HoldingToyReader(source, context)


_HOLDING_ENTRIES: list[tuple[str | bytes, MemberType, bytes]] = [
    ("d1", MemberType.DIRECTORY, b""),
    ("d2", MemberType.DIRECTORY, b""),
    ("f.txt", MemberType.FILE, b"f\n"),
]


def _toya_listing(path: Path, **limits: int) -> list[ArchiveMember]:
    config = archivey.ArchiveyConfig(
        listing_limits=archivey.config.ListingLimits(**limits)
    )
    with open_archive(path, config=config) as reader:
        return reader.members()


def test_an_indexed_reader_holds_members_counted_once(
    clean_registry: None, tmp_path: Path
) -> None:
    """Members an indexed reader holds count with the listed ones while held, and
    once when yielded: limits equal to the listing's totals are not crossed."""
    register_format(_HoldingToyHandler)
    path = _write(tmp_path, build_toya(_HOLDING_ENTRIES))
    members = _toya_listing(path)
    assert [m.name for m in members] == ["f.txt", "d1/", "d2/"]
    # The members and the archive comment, "toy".
    weight = sum(member_metadata_bytes(m) for m in members) + len("toy")
    assert len(_toya_listing(path, max_members=3, max_metadata_bytes=weight)) == 3
    with pytest.raises(archivey.ResourceLimitError, match="max_metadata_bytes"):
        _toya_listing(path, max_metadata_bytes=weight - 1)
    with pytest.raises(
        archivey.ResourceLimitError,
        match=r"max_members=1 \(counted 2 members, 2 of them toy directories\)",
    ):
        _toya_listing(path, max_members=1)


class _HoldingAtOpenReader(ToyReader):
    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        super().__init__(source, context)
        context.hold(ArchiveMember(type=MemberType.FILE, name="early"))


class _HoldingAtOpenHandler(ToyHandler):
    def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
        return _HoldingAtOpenReader(source, context)


def test_a_hold_outside_the_listing_is_a_plugin_bug(
    clean_registry: None, tmp_path: Path
) -> None:
    """hold() counts only while iter_members() lists; at open nothing would count
    it, so it raises rather than doing nothing."""
    register_format(_HoldingAtOpenHandler)
    path = _write(tmp_path, build_toya(_ENTRIES))
    with pytest.raises(PluginError, match=r"only while walk\(\) or"):
        open_archive(path)


class _InfoReadsSourceReader(ToyReader):
    def archive_info(self) -> ReaderArchiveInfo:
        # A live info that reads the source, as a reader that parses a trailer for
        # its comment does: an ``on_source_read`` callback then runs inside it.
        self._source.read_at(0, 1)
        return ReaderArchiveInfo(format_version="1", comment="toy")


class _InfoReadsSourceHandler(ToyHandler):
    def open(
        self, source: ReaderSource, context: ReaderContext
    ) -> _InfoReadsSourceReader:
        return _InfoReadsSourceReader(source, context)


def test_a_pass_refuses_to_move_on_from_inside_a_live_info(
    clean_registry: None, tmp_path: Path
) -> None:
    """A callback inside a live ``info`` that advances a suspended pass is refused,
    as one inside a read of a member stream is: ``info`` holds the shared handle
    lock, which moving the pass on takes again on the same thread."""
    register_format(_InfoReadsSourceHandler)
    path = _write(tmp_path, build_toya(_ENTRIES))
    state: dict[str, object] = {}
    refused: list[BaseException] = []
    outcome: list[object] = []

    def on_read(_progress: object) -> None:
        members = state.pop("members", None)
        if members is None:
            return
        try:
            _member, stream = next(members)  # type: ignore[call-overload]
            if stream is not None:
                stream.read(1)
        except ArchiveyUsageError as exc:
            refused.append(exc)

    def run() -> None:
        with open_archive(
            path,
            concurrent_operations=True,
            on_source_read=on_read,
            source_read_step=0,
        ) as reader:
            members = reader.stream_members()
            next(members)
            state["members"] = members
            outcome.append(reader.info.comment)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(20)
    assert not worker.is_alive(), "advancing the pass from inside info deadlocked"
    assert outcome == ["toy"]
    assert len(refused) == 1
    assert "callback" in str(refused[0])


class _TruthyCheckedReader(ToyReader):
    checked: object = 16

    def open_member(
        self, member: ArchiveMember, locator: tuple[int, int]
    ) -> MemberData:
        data = super().open_member(member, locator)
        # A plugin that passes a flag test through as it is (``flags & 0x10``).
        return MemberData(data.stream, checked=self.checked)  # type: ignore[arg-type]


@pytest.mark.parametrize("checked", [16, "yes"])
def test_a_truthy_checked_that_is_not_a_bool_reads_as_true(
    clean_registry: None, tmp_path: Path, checked: object
) -> None:
    """``MemberData.checked`` is typed ``bool``, but a plugin may pass any truthy
    value; the member reads, verified by the plugin's own check, as with ``True``."""

    class Reader(_TruthyCheckedReader):
        pass

    Reader.checked = checked

    class Handler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> Reader:
            return Reader(source, context)

    register_format(Handler)
    entries = [("a.txt", MemberType.FILE, b"alpha\n")]
    path = _write(tmp_path, build_toya(entries))
    with open_archive(path) as reader, reader.open("a.txt") as stream:
        assert stream.read() == b"alpha\n"


def test_reader_context_calls_raise_after_close() -> None:
    """Once the reader is closed, a context call that would use what it gave back
    (its decoders, limits, diagnostics, speedups) raises ``ArchiveyUsageError``; a
    helper that only converts a value does not."""
    kept: list[ReaderContext] = []

    class _Reader(IndexedReader[None]):
        def iter_members(self) -> Iterator[MemberRecord[None]]:
            return iter(())

        def open_member(self, member: ArchiveMember, locator: None) -> MemberData:
            raise AssertionError("no members")

    class _Handler(IndexedFormatHandler):
        format = ArchiveFormat(
            ContainerFormat("ctx_after_close"), StreamFormat.UNCOMPRESSED
        )
        magic = (Magic(0, b"KEEP"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> _Reader:
            kept.append(context)
            return _Reader()

    with registration_scope():
        register_format(_Handler)
        with open_archive(io.BytesIO(b"KEEP"), format=_Handler.format):
            context = kept[0]
        with pytest.raises(ArchiveyUsageError, match="ReaderContext.speedup"):
            context.speedup("lzw")
        with pytest.raises(ArchiveyUsageError, match="ReaderContext.decompress"):
            context.decompress(io.BytesIO(b""), CompressionAlgorithm.DEFLATE)
        with pytest.raises(ArchiveyUsageError, match="ReaderContext.require_library"):
            context.require_library("zlib", purpose="a late check")
        member = ArchiveMember(type=MemberType.FILE, name="a.txt")
        with pytest.raises(ArchiveyUsageError, match="ReaderContext.set_unix_time"):
            context.set_unix_time(member, "modified", 0, source="a late stamp")
        with pytest.raises(ArchiveyUsageError, match="ReaderContext.set_dos_time"):
            context.set_dos_time(member, "modified", 0, source="a late stamp")
        assert member.modified is None
        assert context.normalize_name("a/b", MemberType.FILE) == "a/b"


def test_a_plugins_members_follow_the_data_field_rule(
    clean_registry: None, tmp_path: Path
) -> None:
    """A reader written before the rule lists by it too: archivey corrects the data
    fields of the members it lists (member-model.md §Data fields) and raises nothing.
    A file, a symlink the reader sized and an entry that declares data keep theirs."""
    stored = (CompressionMethod(CompressionAlgorithm.STORED),)
    crc = {HashAlgorithm.CRC32: b"\0\0\0\0"}
    shapes: dict[str, dict[str, object]] = {
        "dir": {"type": MemberType.DIRECTORY, "size": None, "hashes": crc},
        "dir-with-data": {"type": MemberType.DIRECTORY, "size": 4, "hashes": crc},
        "hard": {"type": MemberType.HARDLINK, "size": 6, "link_target": "file"},
        "link": {"type": MemberType.SYMLINK, "size": None, "link_target": "dé/x"},
        "sized-link": {"type": MemberType.SYMLINK, "size": 9, "link_target": "file"},
        "half-pair": {
            "type": MemberType.SYMLINK,
            "size": None,
            "link_target": "\ud800",
        },
        "device": {"type": MemberType.OTHER, "size": None},
        "anti": {"type": MemberType.ANTI, "size": None},
    }

    class Before(ToyReader):
        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            for record in super().iter_members():
                member = record.member
                for field, value in shapes.get(member.name, {}).items():
                    setattr(member, field, value)
                member.compression = stored
                yield record

    _plugin_with("before", reader=Before)
    entries: list[tuple[str | bytes, MemberType, bytes]] = [
        ("file", MemberType.FILE, b"alpha\n"),
        *((name, MemberType.FILE, b"") for name in shapes),
    ]
    path = _write(tmp_path, build_toya(entries), "t.before")
    with open_archive(path) as reader:
        members = {m.name.rstrip("/"): m for m in reader.members()}
        # Nothing is reported for a corrected field: only the entry that declares data.
        assert [d.code for d in reader.diagnostics.retained] == [
            DiagnosticCode.MEMBER_DATA_IGNORED
        ]

    def fields(name: str) -> tuple[object, ...]:
        member = members[name]
        return member.size, member.compression, dict(member.hashes)

    for name in ("dir", "hard", "device", "anti"):
        assert fields(name) == (0, (), {}), name
    assert fields("dir-with-data") == (4, stored, crc)
    assert members["file"].size == 6 and members["file"].compression == stored
    assert members["link"].size == len("dé/x".encode())
    assert members["sized-link"].size == 9
    # Half a UTF-16 pair has no stored byte behind it: three bytes, as written out.
    assert members["half-pair"].size == 3
    assert (
        sum(m.size for m in members.values() if m.size is not None) == 6 + 4 + 5 + 9 + 3
    )
