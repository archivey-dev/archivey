"""Core's table of its own formats, in registration order, and of its stream codecs
(:data:`CORE_CODECS`).

This is the first form of the manifest's entries
(``openspec/changes/archive/2026-12-26-plugin-platform``, step 1). A reader written
against ``archivey.formats`` does not register itself: its module defines a handler, and
an entry here names that handler by dotted path and adds what a handler cannot declare
yet. Those additions are data, as they will be in a manifest: a trailer at the end of
the source, a refinement of another format's magic, whether the format's magic may sit
behind a self-extracting stub, and whether the reader searches past damage under
``ArchiveyConfig(salvage=...)``. Code an entry needs (a refinement check, a stub-hit
validator) is named by dotted path too.

An entry also repeats, as data, what its handler declares (format, extensions, magic,
probe, password support, requirements, install hint, sequential), so the registry can
read them without importing the reader; ``tests/test_format_table.py`` holds each
entry to its handler.

A reader written against ``BaseArchiveReader`` (ZIP, TAR, 7z, RAR, single-file and
directory) is named by its backend class. No reader module registers itself: the
registry registers the whole table on its first use (:func:`register_core_backends`),
so ``import archivey`` imports no reader.

The order does not decide detection between two built-in formats whose signatures
overlap: a longer signature that starts with a shorter one at the same offset is tried
first (``registry.BackendRegistry.magic_entries``), so deb's wins over ar's, which a
``.deb`` starts with.
"""

from __future__ import annotations

import functools
import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from archivey.internal.open_names import is_core_name
from archivey.internal.streams.codecs.base import Codec
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    ContainerFormat,
    StreamFormat,
    TrailerSignature,
)

if TYPE_CHECKING:
    from archivey.formats import FormatHandler
    from archivey.internal.registry import BackendRegistry

_BACKENDS = "archivey.internal.backends"

# A UDIF image ends with a 512-byte ``koly`` block (``udif.parse_koly``). Its first
# run is a real bzip2 or xz stream, so that magic is one block of the image, and the
# trailer outranks it.
_KOLY = b"koly" + (4).to_bytes(4, "big") + (512).to_bytes(4, "big")
# A pre-10.5 encrypted image ends with ``cdsaencr``; the reader refuses it by name.
_ENCRYPTED_V1 = b"cdsaencr"


@dataclass(frozen=True)
class HandlerEntry:
    """A format whose reader is written against ``archivey.formats``.

    ``handler`` is ``"module:Class"``, or the class itself in the entry a program's
    ``register_format()`` makes (``format_adapter.entry_of``), whose ``probe`` is then
    the function too. The entry repeats, as data, what the handler
    declares as class attributes (design.md §1): ``format``, ``extensions``,
    ``magic`` as ``(offset, bytes)`` pairs, ``probe`` as the dotted path of the
    handler's content probe, ``supports_password``, ``requires`` and
    ``install_hint``, ``sequential`` for a ``SequentialFormatHandler``,
    ``uses_encoding`` and, for an indexed handler, ``non_seekable_reason``. The
    registry and detection read these without importing the handler's module; a
    probe, refinement check or stub validator imports it on its first call.
    ``tests/test_format_table.py`` holds each to its handler.
    ``refused_for_replacement`` names a check ``(head) -> str | None`` of archivey's own
    that ``open_archive`` runs on the first bytes of a source before a replacement
    reader (``FormatPolicy(replace=)``) opens it: it names what such a reader cannot be
    given, or returns ``None``.

    ``refines`` pairs a base format with the dotted path of a check
    ``(peek, name) -> bool``: when the base's magic matches and the check says yes,
    the file is this format. In :data:`HINTED_FORMATS` the path is empty, and the name's
    extension decides where the package's check cannot run. ``behind_stub`` says the
    handler's magic may sit behind an executable stub, which detection then scans for,
    calling ``stub_validator`` on each hit; ``stub_parser_scans`` says that an open with
    no answer from detection (``format=``) runs the same scan, and hands the reader the
    archive alone. ``header_check`` names a check ``(prefix) -> bool`` of archivey's own
    for a file whose first block proves the format, where no signature can
    (``ReadBackend.HEADER_CHECKS``): it runs whatever the file is named, and after every
    signature and trailer. ``salvage`` says the reader searches past damage when
    opened in salvage mode (``ReadBackend.SUPPORTS_SALVAGE``); a reader without it reads
    as the default and records ``SALVAGE_UNAVAILABLE``.

    ``replaceable`` says a plugin may replace the reader (``FormatPolicy(replace=)``):
    an indexed plugin can read the format. ``speedup_codecs`` are the codecs with a
    speed-up package (``StreamCodec.missing_speedups``) that the reader decodes its
    members or payload with, for ``FormatAvailability.faster_with``: list one when the
    reader can hand data in it to the codec layer. ``optional_codecs`` are those that
    need a package and that the reader decodes its members or payload with, for
    ``FormatAvailability.support``: ``PARTIAL`` while one is missing. ``also_decodes``
    is for a method the reader decodes itself, with no :class:`CodecEntry`:
    ``(method, methods its data may hold too)`` pairs. ``methods`` names every such
    method of a package's reader, so that ``FormatPolicy(exclude=)`` takes the name on
    every install (:func:`packaged_methods`). ``options`` is as on
    :class:`ModuleEntry`. ``api`` is the plugin API version a package's manifest asks
    for, and ``None`` for an entry with no manifest.
    """

    handler: str | type[FormatHandler]
    format: ArchiveFormat
    extensions: tuple[str, ...] = ()
    magic: tuple[tuple[int, bytes], ...] = ()
    probe: str | Callable[..., object] | None = None
    supports_password: bool = False
    requires: tuple[str, ...] = ()
    install_hint: str | None = None
    sequential: bool = False
    uses_encoding: bool = False
    non_seekable_reason: str | None = None
    refused_for_replacement: str | None = None
    trailers: tuple[TrailerSignature, ...] = ()
    refines: tuple[tuple[ArchiveFormat, str], ...] = ()
    behind_stub: bool = False
    stub_validator: str | None = None
    stub_parser_scans: bool = False
    header_check: str | None = None
    salvage: bool = False
    replaceable: bool = False
    speedup_codecs: tuple[Codec, ...] = ()
    optional_codecs: tuple[Codec, ...] = ()
    also_decodes: tuple[
        tuple[CompressionAlgorithm, tuple[CompressionAlgorithm, ...]], ...
    ] = ()
    methods: tuple[CompressionAlgorithm, ...] = ()
    options: tuple[str, str] | None = None
    api: tuple[int, int] | None = None


@dataclass(frozen=True)
class ModuleEntry:
    """A reader written against ``BaseArchiveReader``: ``backend`` is the
    ``"module:Class"`` path of its ``ReadBackend``, which the registry registers.
    ``format`` is the one format it reads, set when ``replaceable``,
    ``speedup_codecs`` or ``optional_codecs`` (as on :class:`HandlerEntry`) says
    something about it.

    ``options`` is ``(short name, "module:Class")`` for a format with settings of its
    own: the class ``ArchiveyConfig(format_options=)`` takes an object of, and the name
    that text can call it by (``named_options``)."""

    backend: str
    format: ArchiveFormat | None = None
    replaceable: bool = False
    speedup_codecs: tuple[Codec, ...] = ()
    optional_codecs: tuple[Codec, ...] = ()
    options: tuple[str, str] | None = None


CORE_FORMATS: tuple[HandlerEntry | ModuleEntry, ...] = (
    ModuleEntry(f"{_BACKENDS}.directory_reader:DirectoryReadBackend"),
    ModuleEntry(
        f"{_BACKENDS}.rar.backend:RarReadBackend",
        ArchiveFormat.RAR,
        replaceable=True,
        options=("rar", "archivey.config:RarOptions"),
    ),
    ModuleEntry(
        f"{_BACKENDS}.sevenzip.backend:SevenZipReadBackend",
        ArchiveFormat.SEVEN_Z,
        replaceable=True,
        speedup_codecs=(Codec.DEFLATE, Codec.BZIP2),
        optional_codecs=(
            Codec.PPMD,
            Codec.DEFLATE64,
            Codec.ZSTD,
            Codec.BROTLI,
            Codec.LZ4,
        ),
    ),
    ModuleEntry(f"{_BACKENDS}.single_file_reader:SingleFileBackend"),
    ModuleEntry(f"{_BACKENDS}.tar.backend:TarReadBackend"),
    ModuleEntry(
        f"{_BACKENDS}.zip.backend:ZipReadBackend",
        ArchiveFormat.ZIP,
        replaceable=True,
        speedup_codecs=(Codec.DEFLATE, Codec.BZIP2),
        optional_codecs=(
            Codec.DEFLATE64,
            Codec.ZSTD,
            Codec.PPMD,
            Codec.SHRINK,
            Codec.IMPLODE,
            Codec.REDUCE,
            Codec.DCL_IMPLODE,
        ),
    ),
)


HINTED_FORMATS: tuple[HandlerEntry, ...] = (
    HandlerEntry(
        "archivey-package-formats",
        ArchiveFormat("rpm"),
        uses_encoding=True,
        extensions=(".rpm",),
        magic=((0, b"\xed\xab\xee\xdb"),),
        sequential=True,
        # The compressed payload.
        speedup_codecs=(Codec.GZIP, Codec.BZIP2),
        optional_codecs=(Codec.ZSTD,),
    ),
    HandlerEntry(
        "archivey-package-formats",
        ArchiveFormat("makeself"),
        uses_encoding=True,
        magic=((0, b"#!/bin/sh\n# This script was generated using Makeself "),),
        supports_password=True,
        sequential=True,
        # The compressed payload.
        speedup_codecs=(Codec.GZIP, Codec.BZIP2, Codec.LZOP),
        optional_codecs=(Codec.ZSTD, Codec.LZ4, Codec.BZIP3, Codec.LZOP),
    ),
    HandlerEntry(
        "archivey-package-formats",
        ArchiveFormat("xar"),
        uses_encoding=True,
        non_seekable_reason="its files' data sit anywhere in the heap after the index",
        extensions=(".xar",),
        magic=((0, b"xar!\0"),),
        replaceable=True,
        # Members encoded application/x-gzip (zlib) or application/x-bzip2.
        speedup_codecs=(Codec.ZLIB, Codec.BZIP2),
    ),
    HandlerEntry(
        "archivey-package-formats",
        ArchiveFormat("pkg"),
        uses_encoding=True,
        non_seekable_reason="its files' data sit anywhere in the heap after the index",
        extensions=(".pkg", ".mpkg", ".xip"),
        refines=((ArchiveFormat("xar"), ""),),
        # XAR's members, plus the gzip CPIO Payload and Scripts.
        speedup_codecs=(Codec.ZLIB, Codec.BZIP2, Codec.GZIP),
    ),
    HandlerEntry(
        "archivey-package-formats",
        ArchiveFormat("cab"),
        uses_encoding=True,
        non_seekable_reason="its file table points at folders anywhere in the file",
        extensions=(".cab",),
        magic=((0, b"MSCF\0\0\0\0"),),
        behind_stub=True,
        stub_validator="archivey.internal.hint_checks:cabinet_header",
        stub_parser_scans=True,
        replaceable=True,
        methods=(CompressionAlgorithm("lzx"), CompressionAlgorithm("quantum")),
    ),
    HandlerEntry(
        "archivey-package-formats",
        ArchiveFormat("ar"),
        uses_encoding=True,
        extensions=(".a", ".ar", ".lib"),
        magic=((0, b"!<arch>\n"), (0, b"!<thin>\n")),
        sequential=True,
        salvage=True,
    ),
    HandlerEntry(
        "archivey-package-formats",
        ArchiveFormat("deb"),
        uses_encoding=True,
        extensions=(".deb", ".udeb", ".ddeb"),
        magic=((0, b"!<arch>\ndebian-binary   "), (0, b"!<arch>\ndebian-binary/  ")),
        sequential=True,
        salvage=True,
        # The compressed data tar.
        speedup_codecs=(Codec.GZIP, Codec.BZIP2),
        optional_codecs=(Codec.ZSTD,),
    ),
    HandlerEntry(
        "archivey-package-formats",
        ArchiveFormat("cpio"),
        uses_encoding=True,
        extensions=(".cpio",),
        magic=((0, b"070707"), (0, b"070701"), (0, b"070702"), (0, b"070727")),
        # The binary variant has no signature long enough to go by.
        probe="archivey.internal.hint_checks:binary_cpio",
        sequential=True,
        salvage=True,
    ),
    HandlerEntry(
        "archivey-legacy-formats",
        ArchiveFormat("lha"),
        uses_encoding=True,
        non_seekable_reason="archivey finds each member by seeking past the one before",
        extensions=(".lzh", ".lha"),
        magic=tuple(
            (2, f"-{method}-".encode())
            for method in (
                "lh0",
                "lh1",
                "lh2",
                "lh3",
                "lh4",
                "lh5",
                "lh6",
                "lh7",
                "lhx",
                "lhd",
                "lzs",
                "lz4",
                "lz5",
                "pm0",
                "pm1",
                "pm2",
            )
        ),
        behind_stub=True,
        stub_validator="archivey.internal.hint_checks:lha_member",
        stub_parser_scans=True,
        replaceable=True,
        methods=(CompressionAlgorithm("lzh"),),
    ),
    HandlerEntry(
        "archivey-legacy-formats",
        ArchiveFormat("arj"),
        uses_encoding=True,
        non_seekable_reason="archivey finds each member by seeking past the one before",
        extensions=(".arj",),
        magic=((0, b"\x60\xea"),),
        supports_password=True,
        behind_stub=True,
        stub_validator="archivey.internal.hint_checks:arj_main_header",
        stub_parser_scans=True,
        replaceable=True,
        methods=(CompressionAlgorithm("lzh"), CompressionAlgorithm("arj_fast")),
    ),
    HandlerEntry(
        "archivey-legacy-formats",
        ArchiveFormat("zoo"),
        uses_encoding=True,
        non_seekable_reason=(
            "its directory entries and comments can be anywhere in the file"
        ),
        extensions=(".zoo",),
        magic=((20, b"\xdc\xa7\xc4\xfd"),),
        replaceable=True,
    ),
    HandlerEntry(
        "archivey-disk-images",
        ArchiveFormat("iso"),
        uses_encoding=True,
        non_seekable_reason=(
            "its volume descriptors and directory records are at absolute offsets "
            "in the image"
        ),
        extensions=(".iso", ".cue"),
        magic=(
            (32769, b"CD001"),
            (32769, b"BEA01"),
            (0, b"\0" + b"\xff" * 10 + b"\0"),
        ),
        # A replacement reader gets no raw CD sectors: the package strips them itself.
        refused_for_replacement="archivey.internal.hint_checks:raw_cd_image",
        replaceable=True,
    ),
    HandlerEntry(
        "archivey-disk-images",
        ArchiveFormat("squashfs"),
        uses_encoding=True,
        non_seekable_reason="its directory and inode tables come after the file data",
        extensions=(".squashfs", ".sqfs", ".snap"),
        magic=((0, b"hsqs"), (0, b"sqsh")),
        # An AppImage: a Linux program with the image after it.
        behind_stub=True,
        stub_validator="archivey.internal.hint_checks:squashfs_superblock",
        stub_parser_scans=True,
        replaceable=True,
        # LZO blocks only. gzip blocks are at most 1 MiB and passed with no decoded
        # size, far below rapidgzip's AUTO gate, so zlib is not listed.
        speedup_codecs=(Codec.LZO,),
        optional_codecs=(Codec.ZSTD, Codec.LZ4_BLOCK, Codec.LZO),
    ),
    HandlerEntry(
        "archivey-dmg",
        ArchiveFormat("dmg"),
        non_seekable_reason=(
            "its run tables are at the end of the image and the filesystem metadata "
            "can be anywhere in it"
        ),
        magic=((0, _KOLY), (0, b"encrcdsa")),
        # A raw disk or volume, which has no trailer.
        header_check="archivey.internal.hint_checks:apple_disk",
        supports_password=True,
        trailers=(
            TrailerSignature(
                512,
                _KOLY,
                ArchiveFormat("dmg"),
                preempts=(ArchiveFormat.BZ2, ArchiveFormat.XZ),
            ),
            TrailerSignature(len(_ENCRYPTED_V1), _ENCRYPTED_V1, ArchiveFormat("dmg")),
        ),
        replaceable=True,
        methods=(
            CompressionAlgorithm("adc"),
            CompressionAlgorithm("lzfse"),
            CompressionAlgorithm("lzvn"),
        ),
        # An LZFSE stream may hold LZVN blocks, so turning LZVN off turns LZFSE off too.
        also_decodes=(
            (CompressionAlgorithm("lzfse"), (CompressionAlgorithm("lzvn"),)),
        ),
    ),
)
"""The formats whose readers left archivey for a package of their own (the hint table,
design.md §4). ``handler`` holds the name of that distribution. The rest is data, except
``probe``, ``stub_validator`` and ``refused_for_replacement``: checks of archivey's own
(``hint_checks``). The package lists none of them.

Core keeps the format's name, its signatures, its extensions and the packages it reads
with, so the file is recognised on every install. Where the package is missing,
turned off or cannot be used, the open says so, and the file is never read as another
format. The names, signatures and extensions are the package's: no other distribution
gets them (``format_adapter.register_hint``). A program that registers a format of its
own gets the name of none, and one with a hinted signature is accepted but asked last,
as with a signature of a core format. ``FormatPolicy(replace=)`` takes the ones that are
``replaceable``. Each line needs a test that holds the package's manifest to it."""


@dataclass(frozen=True)
class CodecEntry:
    """A stream codec of core's, as data (plugin plan task 1.1a, design.md §6).

    ``codec`` is the codec's id. The stream facet is ``stream``, the format of a file
    compressed as a whole with it (``None`` for a coder only containers use),
    ``extensions`` (the names such files are given besides the canonical one) and
    ``magic`` as ``(offset, bytes)`` pairs. ``method`` is the compression method its
    data runs, the one a ``FormatPolicy`` ``exclude=`` entry refuses it by (``None``
    for an encoding that compresses nothing), and ``also_decodes`` the methods its data
    runs too (every xz stream holds LZMA2 data). The policy reads the last two
    (:func:`stream_methods`, :func:`decodes_with`);
    ``tests/test_format_table.py`` holds each entry's stream facet to its codec, its
    method to ZIP's and 7z's method tables and the readers' calls by method, and
    pins what the policy reads.

    ``package`` is the distribution that decodes it, for a codec that left archivey for
    a package of its own. The row is then what archivey keeps of the codec, as
    :data:`HINTED_FORMATS` is of a format: the package's manifest lists it as a
    ``[[codec]]`` named ``stream``, or with no ``stream`` as a ``[[method]]`` named
    ``method``, and until the package registers it a stand-in answers for it
    (``codec_adapter.register_codec_hint``).
    """

    codec: Codec
    method: CompressionAlgorithm | None
    stream: StreamFormat | None = None
    extensions: tuple[str, ...] = ()
    magic: tuple[tuple[int, bytes], ...] = ()
    also_decodes: tuple[CompressionAlgorithm, ...] = ()
    package: str | None = None


@dataclass(frozen=True)
class HandlerCodecEntry:
    """A codec that a package of its own decodes, as data: what
    :class:`HandlerEntry` is for a format, for a ``CodecHandler``.

    ``name`` is a :class:`~archivey.types.StreamFormat` for a compressed file type, and
    a :class:`~archivey.types.CompressionAlgorithm` for a method that only containers
    use, which has no ``extensions``, ``magic`` or ``probe``. ``handler`` is the
    ``"module:Class"`` path, and ``probe`` a path too. ``extensions`` are those besides
    the name's own. The rest a handler declares is read from its class at the first
    decode, which runs the package's code anyway."""

    handler: str
    name: StreamFormat | CompressionAlgorithm
    extensions: tuple[str, ...] = ()
    magic: tuple[tuple[int, bytes], ...] = ()
    probe: str | None = None
    requires: tuple[str, ...] = ()
    speedups: tuple[str, ...] = ()
    install_hint: str | None = None


_M = CompressionAlgorithm
_S = StreamFormat

CORE_CODECS: tuple[CodecEntry, ...] = (
    CodecEntry(Codec.STORED, _M.STORED, _S.UNCOMPRESSED),
    CodecEntry(Codec.GZIP, _M.DEFLATE, _S.GZIP, magic=((0, b"\x1f\x8b"),)),
    CodecEntry(Codec.BZIP2, _M.BZIP2, _S.BZIP2, magic=((0, b"BZh"),)),
    CodecEntry(
        Codec.XZ,
        _M.XZ,
        _S.XZ,
        magic=((0, b"\xfd7zXZ\x00"),),
        also_decodes=(_M.LZMA2,),
    ),
    CodecEntry(Codec.LZIP, _M.LZMA, _S.LZIP, magic=((0, b"LZIP"),)),
    CodecEntry(Codec.LZMA_ALONE, _M.LZMA, _S.LZMA_ALONE),
    CodecEntry(Codec.LZMA, _M.LZMA),
    CodecEntry(Codec.LZMA2, _M.LZMA2),
    CodecEntry(Codec.DEFLATE, _M.DEFLATE),
    CodecEntry(Codec.ZLIB, _M.DEFLATE, _S.ZLIB, extensions=(".zlib",)),
    CodecEntry(Codec.ZSTD, _M.ZSTD, _S.ZSTD, magic=((0, b"(\xb5/\xfd"),)),
    CodecEntry(
        Codec.LZ4,
        _M("lz4"),
        _S("lz4"),
        magic=((0, b'\x04"M\x18'), (0, b"\x02!L\x18")),
        package="archivey-compressors",
    ),
    CodecEntry(
        Codec.BROTLI,
        _M("brotli"),
        _S("br"),
        extensions=(".brotli",),
        package="archivey-compressors",
    ),
    CodecEntry(
        Codec.UNIX_COMPRESS,
        _M("lzw"),
        _S("Z"),
        magic=((0, b"\x1f\x9d"),),
        package="archivey-legacy-formats",
    ),
    CodecEntry(Codec.PPMD, _M.PPMD),
    CodecEntry(Codec.DEFLATE64, _M.DEFLATE64),
    CodecEntry(Codec.SHRINK, _M("shrink"), package="archivey-legacy-formats"),
    CodecEntry(Codec.IMPLODE, _M("implode"), package="archivey-legacy-formats"),
    CodecEntry(Codec.REDUCE, _M("reduce"), package="archivey-legacy-formats"),
    CodecEntry(Codec.DCL_IMPLODE, _M("dcl_implode"), package="archivey-legacy-formats"),
    CodecEntry(
        Codec.LZOP,
        _M("lzo"),
        _S("lzo"),
        magic=((0, b"\x89LZO\x00\r\n\x1a\n"),),
        package="archivey-compressors",
    ),
    CodecEntry(
        Codec.MOZLZ4,
        _M("lz4"),
        _S("mozlz4"),
        extensions=(".jsonlz4", ".baklz4"),
        magic=((0, b"mozLz40\x00"),),
        package="archivey-compressors",
    ),
    CodecEntry(Codec.LZ4_BLOCK, _M("lz4"), package="archivey-compressors"),
    CodecEntry(
        Codec.BZIP3,
        _M("bzip3"),
        _S("bz3"),
        magic=((0, b"BZ3v1"),),
        package="archivey-compressors",
    ),
    CodecEntry(
        Codec.SNAPPY,
        _M("snappy"),
        _S("sz"),
        magic=((0, b"\xff\x06\x00\x00sNaPpY"),),
        package="archivey-compressors",
    ),
    CodecEntry(
        Codec.PBZX,
        _M.XZ,
        _S("pbzx"),
        magic=((0, b"pbzx"),),
        also_decodes=(_M.LZMA2,),
        package="archivey-package-formats",
    ),
    CodecEntry(Codec.LZO, _M("lzo"), package="archivey-compressors"),
    CodecEntry(Codec.UU, None, _S.UU, extensions=(".uue",)),
    CodecEntry(Codec.BASE64, None, _S.BASE64, extensions=(".base64",)),
)


@functools.cache
def stream_methods() -> Mapping[StreamFormat, CompressionAlgorithm]:
    """The method each whole-file compression decodes with, so a method in
    ``FormatPolicy(exclude=)`` refuses a file compressed with it as a whole too. The
    single-file reader lists the same method in its member's ``compression``. The
    encodings (uuencode, base64) compress nothing and an uncompressed file runs no
    decoder: neither has a row."""
    return {
        entry.stream: entry.method
        for entry in CORE_CODECS
        if entry.stream is not None
        and entry.method is not None
        and entry.method is not CompressionAlgorithm.STORED
    }


@functools.cache
def _decodes_with() -> Mapping[CompressionAlgorithm, tuple[CompressionAlgorithm, ...]]:
    table: dict[CompressionAlgorithm, tuple[CompressionAlgorithm, ...]] = {}
    for codec in CORE_CODECS:
        if codec.method is not None and codec.also_decodes:
            table[codec.method] = (codec.method, *codec.also_decodes)
    for entry in (*CORE_FORMATS, *HINTED_FORMATS):
        if isinstance(entry, HandlerEntry):
            for method, others in entry.also_decodes:
                table[method] = (method, *others)
    return table


def decodes_with(method: CompressionAlgorithm) -> tuple[CompressionAlgorithm, ...]:
    """``method`` and the methods its data runs too: every xz stream holds LZMA2 data,
    so turning LZMA2 off turns xz off. Not the reverse: 7z's LZMA2 has no xz container
    around it."""
    return _decodes_with().get(method, (method,))


@functools.cache
def packaged_methods() -> frozenset[CompressionAlgorithm]:
    """The methods only a package of archivey's decodes. ``CompressionAlgorithm`` has no
    constants for them, only names."""
    codecs = {c.method for c in CORE_CODECS if c.package and c.method is not None}
    read = {m for e in HINTED_FORMATS for m in e.methods}
    return frozenset(m for m in codecs | read if not is_core_name(m))


@functools.cache
def script_signatures() -> Mapping[bytes, ArchiveFormat]:
    """The formats whose files start with a script (makeself), by the script's first
    bytes. ``core.py`` names such a file when another format's reader refused it."""
    return {
        magic: entry.format
        for entry in (*CORE_FORMATS, *HINTED_FORMATS)
        if isinstance(entry, HandlerEntry)
        for offset, magic in entry.magic
        if offset == 0 and magic.startswith(b"#!")
    }


@functools.cache
def replaceable_containers() -> frozenset[ContainerFormat]:
    """The containers of archivey's own a plugin can replace (``FormatPolicy(replace=)``):
    the ones an indexed plugin can read. TAR, ar, CPIO and RAW_STREAM read in one pass,
    and DIRECTORY is not a file."""
    return frozenset(
        entry.format.container
        for entry in (*CORE_FORMATS, *HINTED_FORMATS)
        if entry.replaceable and entry.format is not None
    )


@functools.cache
def _speedup_codecs() -> Mapping[ContainerFormat, tuple[Codec, ...]]:
    return {
        entry.format.container: entry.speedup_codecs
        for entry in (*CORE_FORMATS, *HINTED_FORMATS)
        if entry.speedup_codecs and entry.format is not None
    }


def container_speedup_codecs(container: ContainerFormat) -> tuple[Codec, ...]:
    """The ``speedup_codecs`` of the entry that reads ``container``. The format's own
    stream codec (``tar.gz``'s gzip) is not among them."""
    return _speedup_codecs().get(container, ())


@functools.cache
def _optional_codecs() -> Mapping[ContainerFormat, tuple[Codec, ...]]:
    return {
        entry.format.container: entry.optional_codecs
        for entry in (*CORE_FORMATS, *HINTED_FORMATS)
        if entry.optional_codecs and entry.format is not None
    }


def container_optional_codecs(container: ContainerFormat) -> tuple[Codec, ...]:
    """The ``optional_codecs`` of the entry that reads ``container``. The format's own
    stream codec (``tar.zst``'s zstd) is not among them."""
    return _optional_codecs().get(container, ())


def load(path: str) -> object:
    """The object a ``"module:name"`` path names, importing the module."""
    module, _, name = path.partition(":")
    return getattr(importlib.import_module(module), name)


def handler_entry(fmt: ArchiveFormat) -> HandlerEntry | None:
    """archivey's own entry for ``fmt`` when its reader is written against
    ``archivey.formats``, the hint for a package's format included, else ``None``.
    A hint's ``handler`` is the package's name, not a path to load."""
    for entry in (*CORE_FORMATS, *HINTED_FORMATS):
        if isinstance(entry, HandlerEntry) and entry.format == fmt:
            return entry
    return None


def register_core_backends(registry: BackendRegistry) -> None:
    """Register every format of :data:`CORE_FORMATS` in ``registry``, in table order,
    then the places :data:`HINTED_FORMATS` keeps.

    The registry calls it on its first use (``registry.get_registry``). It imports the
    modules of the ``*ReadBackend`` classes (ZIP, TAR, 7z, RAR, single-file, directory),
    which import the big readers only on the first open. A format written against
    ``archivey.formats`` is registered from its entry alone: its module is imported on
    the first open of the format, or when detection first calls its probe, refinement
    check or stub validator. Every backend goes to ``registry``, which must be the
    process-wide one: the compressed-pair spellings (``"ar.gz"``) it adds are
    process-wide too, so a second registry would disagree with them.
    """
    from archivey.internal import registry as registry_module

    assert registry is registry_module._registry, (
        "core registers in the shared registry"
    )
    from archivey.internal.base_reader import ReadBackend
    from archivey.internal.codec_adapter import register_codec_hint
    from archivey.internal.format_adapter import register_entry, register_hint
    from archivey.internal.providers import CORE_PROVIDER

    for entry in CORE_FORMATS:
        if isinstance(entry, ModuleEntry):
            backend = load(entry.backend)
            assert isinstance(backend, type) and issubclass(backend, ReadBackend)
            registry.register_reader(backend)
            continue
        register_entry(registry, entry, provider=CORE_PROVIDER)
    for entry in HINTED_FORMATS:
        register_hint(registry, entry)
    # A method that a codec of archivey's own decodes too (pbzx holds xz) is no
    # package's.
    ours = {row.method for row in CORE_CODECS if row.package is None}
    for row in CORE_CODECS:
        if row.package is not None:
            register_codec_hint(
                registry,
                row.codec,
                row.package,
                stream=row.stream,
                method=None if row.method in ours else row.method,
                extensions=row.extensions,
                magic=row.magic,
            )
