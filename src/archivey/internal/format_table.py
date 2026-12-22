"""Core's table of its own formats, in registration order, and of its stream codecs
(:data:`CORE_CODECS`).

This is the first form of the manifest's entries (``openspec/changes/plugin-platform``,
step 1). A reader written against ``archivey.formats`` does not register itself: its
module defines a handler, and an entry here names that handler by dotted path and adds
what a handler cannot declare yet. Those additions are data, as they will be in a
manifest: a trailer at the end of the source, a refinement of another format's magic,
whether the format's magic may sit behind a self-extracting stub, and whether the
reader searches past damage under ``ArchiveyConfig(salvage=...)``. Code an entry
needs (a refinement check, a stub-hit validator) is named by dotted path too.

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

import importlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from archivey.internal.streams.codecs.base import Codec
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    MagicSignature,
    StreamFormat,
    TrailerSignature,
)

if TYPE_CHECKING:
    from archivey.internal.registry import BackendRegistry

_BACKENDS = "archivey.internal.backends"

# A UDIF image ends with a 512-byte ``koly`` block (``udif.parse_koly``). Its first
# run is a real bzip2 or xz stream, so that magic is one block of the image, and the
# trailer outranks it.
_KOLY = b"koly" + (4).to_bytes(4, "big") + (512).to_bytes(4, "big")
# A pre-10.5 encrypted image ends with ``cdsaencr``; the reader refuses it by name.
_ENCRYPTED_V1 = b"cdsaencr"
# The first line and the start of the second of every makeself script. ``core.py``
# reads it too, to name a makeself file that another format's reader refused.
MAKESELF_MAGIC = b"#!/bin/sh\n# This script was generated using Makeself "


@dataclass(frozen=True)
class HandlerEntry:
    """A format whose reader is written against ``archivey.formats``.

    ``handler`` is ``"module:Class"``. The entry repeats, as data, what the handler
    declares as class attributes (design.md §1): ``format``, ``extensions``,
    ``magic`` as ``(offset, bytes)`` pairs, ``probe`` as the dotted path of the
    handler's content probe, ``supports_password``, ``requires`` and
    ``install_hint``, ``sequential`` for a ``SequentialFormatHandler``,
    ``uses_encoding`` and, for an indexed handler, ``non_seekable_reason``. The
    registry and detection read these without importing the handler's module; a
    probe, refinement check or stub validator imports it on its first call.
    ``tests/test_format_table.py`` holds each to its handler. ``before_open``
    names a check ``(source, archive_name, replaced) -> str | None`` that
    ``open_archive`` runs on a seekable source resolved as this format before the
    reader opens it: it raises for bytes the reader refuses by name, and returns what
    a replacement reader (``replaced``) cannot read, which ``open_archive`` refuses.

    ``refines`` pairs a base format with the dotted path of a check
    ``(peek, name) -> bool``: when the base's magic matches and the check says yes,
    the file is this format. ``behind_stub`` says the handler's magic may sit behind
    an executable stub, which detection then scans for, calling ``stub_validator`` on
    each hit; ``stub_parser_scans`` says the reader runs its own capped scan at open.
    ``salvage`` says the reader searches past damage when opened in salvage mode
    (``ReadBackend.SUPPORTS_SALVAGE``); a reader without it reads as the default and
    records ``SALVAGE_UNAVAILABLE``.
    """

    handler: str
    format: ArchiveFormat
    extensions: tuple[str, ...] = ()
    magic: tuple[tuple[int, bytes], ...] = ()
    probe: str | None = None
    supports_password: bool = False
    requires: tuple[str, ...] = ()
    install_hint: str | None = None
    sequential: bool = False
    uses_encoding: bool = False
    non_seekable_reason: str | None = None
    before_open: str | None = None
    trailers: tuple[TrailerSignature, ...] = ()
    refines: tuple[tuple[ArchiveFormat, str], ...] = ()
    behind_stub: bool = False
    stub_validator: str | None = None
    stub_parser_scans: bool = False
    salvage: bool = False


@dataclass(frozen=True)
class ModuleEntry:
    """A reader written against ``BaseArchiveReader``: ``backend`` is the
    ``"module:Class"`` path of its ``ReadBackend``, which the registry registers."""

    backend: str


CORE_FORMATS: tuple[HandlerEntry | ModuleEntry, ...] = (
    HandlerEntry(
        f"{_BACKENDS}.deb_reader:DebHandler",
        ArchiveFormat.DEB,
        uses_encoding=True,
        extensions=(".deb", ".udeb", ".ddeb"),
        magic=((0, b"!<arch>\ndebian-binary   "), (0, b"!<arch>\ndebian-binary/  ")),
        sequential=True,
        salvage=True,
    ),
    HandlerEntry(
        f"{_BACKENDS}.ar_reader:ArHandler",
        ArchiveFormat.AR,
        uses_encoding=True,
        extensions=(".a", ".ar", ".lib"),
        magic=((0, b"!<arch>\n"), (0, b"!<thin>\n")),
        sequential=True,
        salvage=True,
    ),
    HandlerEntry(
        f"{_BACKENDS}.arj_reader:ArjHandler",
        ArchiveFormat.ARJ,
        uses_encoding=True,
        non_seekable_reason="archivey finds each member by seeking past the one before",
        extensions=(".arj",),
        magic=((0, b"\x60\xea"),),
        supports_password=True,
        behind_stub=True,
        stub_validator=f"{_BACKENDS}.arj_reader:validate_stub_hit",
        stub_parser_scans=True,
    ),
    HandlerEntry(
        f"{_BACKENDS}.cab_reader:CabHandler",
        ArchiveFormat.CAB,
        uses_encoding=True,
        non_seekable_reason="its file table points at folders anywhere in the file",
        extensions=(".cab",),
        magic=((0, b"MSCF\0\0\0\0"),),
    ),
    HandlerEntry(
        f"{_BACKENDS}.cpio_reader:CpioHandler",
        ArchiveFormat.CPIO,
        uses_encoding=True,
        extensions=(".cpio",),
        magic=((0, b"070707"), (0, b"070701"), (0, b"070702"), (0, b"070727")),
        probe=f"{_BACKENDS}.cpio_reader:_binary_probe",
        sequential=True,
        salvage=True,
    ),
    ModuleEntry(f"{_BACKENDS}.directory_reader:DirectoryReadBackend"),
    HandlerEntry(
        f"{_BACKENDS}.dmg_reader:DmgHandler",
        ArchiveFormat.DMG,
        non_seekable_reason=(
            "its run tables are at the end of the image and the filesystem metadata "
            "can be anywhere in it"
        ),
        magic=((0, _KOLY), (0, b"encrcdsa")),
        supports_password=True,
        trailers=(
            TrailerSignature(
                512,
                _KOLY,
                ArchiveFormat.DMG,
                preempts=(ArchiveFormat.BZ2, ArchiveFormat.XZ),
            ),
            TrailerSignature(len(_ENCRYPTED_V1), _ENCRYPTED_V1, ArchiveFormat.DMG),
        ),
    ),
    HandlerEntry(
        f"{_BACKENDS}.iso_reader:IsoHandler",
        ArchiveFormat.ISO,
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
        before_open=f"{_BACKENDS}.iso_reader:check_raw_sectors",
    ),
    HandlerEntry(
        f"{_BACKENDS}.lha_reader:LhaHandler",
        ArchiveFormat.LHA,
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
        stub_validator=f"{_BACKENDS}.lha_reader:validate_stub_hit",
        stub_parser_scans=True,
    ),
    HandlerEntry(
        f"{_BACKENDS}.makeself_reader:MakeselfHandler",
        ArchiveFormat.MAKESELF,
        uses_encoding=True,
        magic=((0, MAKESELF_MAGIC),),
        supports_password=True,
        sequential=True,
    ),
    # pkg before xar would change nothing: a refinement is looked up by its base.
    HandlerEntry(
        f"{_BACKENDS}.xar_reader:XarHandler",
        ArchiveFormat.XAR,
        uses_encoding=True,
        non_seekable_reason="its files' data sit anywhere in the heap after the index",
        extensions=(".xar",),
        magic=((0, b"xar!\0"),),
    ),
    HandlerEntry(
        f"{_BACKENDS}.pkg_reader:PkgHandler",
        ArchiveFormat.PKG,
        uses_encoding=True,
        non_seekable_reason="its files' data sit anywhere in the heap after the index",
        extensions=(".pkg", ".mpkg", ".xip"),
        refines=((ArchiveFormat.XAR, f"{_BACKENDS}.pkg_reader:is_package"),),
    ),
    ModuleEntry(f"{_BACKENDS}.rar.reader:RarReadBackend"),
    HandlerEntry(
        f"{_BACKENDS}.rpm_reader:RpmHandler",
        ArchiveFormat.RPM,
        uses_encoding=True,
        extensions=(".rpm",),
        magic=((0, b"\xed\xab\xee\xdb"),),
        sequential=True,
    ),
    ModuleEntry(f"{_BACKENDS}.sevenzip.reader:SevenZipReadBackend"),
    ModuleEntry(f"{_BACKENDS}.single_file_reader:SingleFileBackend"),
    HandlerEntry(
        f"{_BACKENDS}.squashfs_reader:SquashfsHandler",
        ArchiveFormat.SQUASHFS,
        uses_encoding=True,
        non_seekable_reason="its directory and inode tables come after the file data",
        extensions=(".squashfs", ".sqfs", ".snap"),
        magic=((0, b"hsqs"), (0, b"sqsh")),
    ),
    ModuleEntry(f"{_BACKENDS}.tar.reader:TarReadBackend"),
    ModuleEntry(f"{_BACKENDS}.zip.reader:ZipReadBackend"),
)


@dataclass(frozen=True)
class CodecEntry:
    """A stream codec of core's, as data (plugin plan task 1.1a, design.md §6).

    ``codec`` is the codec's id. The stream facet is ``stream``, the format of a file
    compressed as a whole with it (``None`` for a coder only containers use),
    ``extensions`` (the names such files are given besides the canonical one) and
    ``magic`` as ``(offset, bytes)`` pairs. ``method`` is the compression method its
    data runs, the one a ``FormatPolicy`` ``exclude=`` entry refuses it by (``None``
    for an encoding that compresses nothing), and ``also_decodes`` the methods its data
    runs too (every xz stream holds LZMA2 data). The policy's tables are to read these in step 2;
    ``tests/test_format_table.py`` holds each entry's stream facet to its codec, its
    method to ZIP's and 7z's method tables and the readers' calls by method, and both
    to the policy's tables.
    """

    codec: Codec
    method: CompressionAlgorithm | None
    stream: StreamFormat | None = None
    extensions: tuple[str, ...] = ()
    magic: tuple[tuple[int, bytes], ...] = ()
    also_decodes: tuple[CompressionAlgorithm, ...] = ()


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
        _M.LZ4,
        _S.LZ4,
        magic=((0, b'\x04"M\x18'), (0, b"\x02!L\x18")),
    ),
    CodecEntry(Codec.BROTLI, _M.BROTLI, _S.BROTLI, extensions=(".brotli",)),
    CodecEntry(
        Codec.UNIX_COMPRESS, _M.LZW, _S.UNIX_COMPRESS, magic=((0, b"\x1f\x9d"),)
    ),
    CodecEntry(Codec.PPMD, _M.PPMD),
    CodecEntry(Codec.DEFLATE64, _M.DEFLATE64),
    CodecEntry(Codec.SHRINK, _M.SHRINK),
    CodecEntry(Codec.IMPLODE, _M.IMPLODE),
    CodecEntry(Codec.REDUCE, _M.REDUCE),
    CodecEntry(Codec.DCL_IMPLODE, _M.DCL_IMPLODE),
    CodecEntry(Codec.LZOP, _M.LZO, _S.LZOP, magic=((0, b"\x89LZO\x00\r\n\x1a\n"),)),
    CodecEntry(
        Codec.MOZLZ4,
        _M.LZ4,
        _S.MOZLZ4,
        extensions=(".jsonlz4", ".baklz4"),
        magic=((0, b"mozLz40\x00"),),
    ),
    CodecEntry(Codec.LZ4_BLOCK, _M.LZ4),
    CodecEntry(Codec.BZIP3, _M.BZIP3, _S.BZIP3, magic=((0, b"BZ3v1"),)),
    CodecEntry(
        Codec.SNAPPY, _M.SNAPPY, _S.SNAPPY, magic=((0, b"\xff\x06\x00\x00sNaPpY"),)
    ),
    CodecEntry(
        Codec.PBZX, _M.XZ, _S.PBZX, magic=((0, b"pbzx"),), also_decodes=(_M.LZMA2,)
    ),
    CodecEntry(Codec.LZO, _M.LZO),
    CodecEntry(Codec.UU, None, _S.UU, extensions=(".uue",)),
    CodecEntry(Codec.BASE64, None, _S.BASE64, extensions=(".base64",)),
)


def load(path: str) -> object:
    """The object a ``"module:name"`` path names, importing the module."""
    module, _, name = path.partition(":")
    return getattr(importlib.import_module(module), name)


def handler_entry(fmt: ArchiveFormat) -> HandlerEntry | None:
    """The table's entry for ``fmt`` when its reader is written against
    ``archivey.formats``, else ``None``."""
    for entry in CORE_FORMATS:
        if isinstance(entry, HandlerEntry) and entry.format == fmt:
            return entry
    return None


def _backend_attributes(entry: HandlerEntry) -> dict[str, object]:
    """The backend attributes the entry sets beyond what the handler declares.

    A refinement check and a stub validator are imported on their first call
    (``format_adapter._lazy``), so registering imports no reader module.
    """
    from archivey.internal.format_adapter import _lazy

    attrs: dict[str, object] = {}
    if entry.salvage:
        attrs["SUPPORTS_SALVAGE"] = True
    if entry.trailers:
        attrs["TRAILER"] = entry.trailers
    if entry.refines:
        attrs["MAGIC_REFINEMENTS"] = tuple(
            (base, _lazy(check)) for base, check in entry.refines
        )
    if entry.behind_stub:
        attrs["SFX_MAGIC"] = tuple(
            MagicSignature(offset, data, entry.format) for offset, data in entry.magic
        )
        if entry.stub_validator is not None:
            attrs["SFX_HIT_VALIDATOR"] = staticmethod(_lazy(entry.stub_validator))
        attrs["SFX_PARSER_SCANS"] = entry.stub_parser_scans
    return attrs


def register_core_backends(registry: BackendRegistry) -> None:
    """Register every format of :data:`CORE_FORMATS` in ``registry``, in table order.

    The registry calls it on its first use (``registry.get_registry``). It imports the
    modules of the ``BaseArchiveReader`` formats (ZIP, TAR, 7z, RAR, single-file,
    directory), which core keeps. A format written against ``archivey.formats`` is
    registered from its entry alone: its module is imported on the first open of the
    format, or when detection first calls its probe, refinement check or stub
    validator. Every backend goes to ``registry``, which must be the process-wide one:
    the compressed-pair spellings (``"ar.gz"``) it adds are process-wide too, so a
    second registry would disagree with them.
    """
    from archivey.internal import registry as registry_module

    assert registry is registry_module._registry, (
        "core registers in the shared registry"
    )
    from archivey.internal.base_reader import ReadBackend
    from archivey.internal.format_adapter import register_builtin_format

    for entry in CORE_FORMATS:
        if isinstance(entry, ModuleEntry):
            backend = load(entry.backend)
            assert isinstance(backend, type) and issubclass(backend, ReadBackend)
            registry.register_reader(backend)
            continue
        register_builtin_format(registry, entry, **_backend_attributes(entry))
