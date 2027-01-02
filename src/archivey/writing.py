"""Create archives and compressed files.

**Experimental.** Every name in this module is outside the stability policy: any release
may change or remove it, a patch release included, with no deprecation warning first.

:func:`create_archive` starts a ZIP, a 7z or a TAR, plain or compressed, and returns an
:class:`ArchiveWriter` to add members to. :func:`create_stream` compresses one stream of
bytes (gzip, bzip2, xz or zstd).

Both write to a path or to a binary stream such as a pipe, and both follow the same rule
on failure: output that looks complete is complete. A path gets its file only when
everything was written, so a failed write leaves an older file there untouched. A stream
is left with output that readers refuse.

The same calls give the same bytes. Nothing written holds the current time, the user or
the machine, with two exceptions: a time without a zone is read as this machine's local
time, and a ZIP's old DOS time field, which has no zone, holds every time as this
machine's local time. Pass ``reproducible=True`` where that matters. Compressed bytes do
depend on the version of the compression library.
"""

from __future__ import annotations

import functools
import io
import os
import warnings
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime
from os import PathLike
from types import TracebackType
from typing import Any, BinaryIO, Final, Literal, Self, TypeVar, cast

from archivey.config import ArchiveyConfig, ExtractionLimits
from archivey.cost import ListingCost, StreamCapability
from archivey.diagnostics import (
    DiagnosticCode,
    DiagnosticSummary,
    OnDiagnostic,
)
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    UnsupportedFeatureError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.arg_checks import (
    check_bool,
    check_callable,
    check_config,
    check_extraction_limits,
    check_instance,
    describe_value,
)
from archivey.internal.backends.directory_reader import DirectoryReader
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.caller_stop import public_methods
from archivey.internal.diagnostic_contexts import (
    MemberMetadataDroppedContext,
    MemberNameUnsafeContext,
    MemberNotWrittenContext,
    MemberSourceGrewContext,
    NameDuplicateContext,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector, DiagnosticScope
from archivey.internal.enum_args import coerce_enum
from archivey.internal.format_args import (
    coerce_archive_format,
    coerce_stream_or_archive_format,
)
from archivey.internal.overrides import override
from archivey.internal.writing.backend import WriteBackend
from archivey.internal.writing.blocks import block_encoder, check_block_size
from archivey.internal.writing.destination import (
    coerce_overwrite,
    destination_path,
    make_destination,
)
from archivey.internal.writing.disk import (
    DiskReader,
    default_name,
    identity_of,
    split_path,
)
from archivey.internal.writing.encoders import (
    EncodedOutput,
    Encoder,
    StoredEncoder,
    resolve_level,
    stream_encoder,
    zstd_module,
)
from archivey.internal.writing.names import checked_name
from archivey.internal.writing.sevenzip import SevenZipWriteBackend
from archivey.internal.writing.tar import TarWriteBackend
from archivey.internal.writing.transfer import Transfer, check_total, data_key
from archivey.internal.writing.writer import MemberWriter, bytes_chunks, stream_chunks
from archivey.internal.writing.zip import ZipWriteBackend
from archivey.reader import ArchiveStream, ForwardArchiveReader, MemberSelector
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    CompressionAlgorithm,
    ContainerFormat,
    MemberFilter,
    MemberType,
    OnProblem,
    StreamFormat,
)

__all__ = ["ArchiveWriter", "create_archive", "create_stream"]

_FormatT = TypeVar("_FormatT", ArchiveFormat, StreamFormat)

_ARCHIVE_SUFFIXES: Final[Mapping[str, ArchiveFormat]] = {
    ".tar": ArchiveFormat.TAR,
    ".tar.gz": ArchiveFormat.TAR_GZ,
    ".tgz": ArchiveFormat.TAR_GZ,
    ".tar.bz2": ArchiveFormat.TAR_BZ2,
    ".tbz2": ArchiveFormat.TAR_BZ2,
    ".tbz": ArchiveFormat.TAR_BZ2,
    ".tar.xz": ArchiveFormat.TAR_XZ,
    ".txz": ArchiveFormat.TAR_XZ,
    ".tar.zst": ArchiveFormat.TAR_ZST,
    ".tzst": ArchiveFormat.TAR_ZST,
    ".zip": ArchiveFormat.ZIP,
    ".7z": ArchiveFormat.SEVEN_Z,
}
_STREAM_SUFFIXES: Final[Mapping[str, StreamFormat]] = {
    ".gz": StreamFormat.GZIP,
    ".bz2": StreamFormat.BZIP2,
    ".xz": StreamFormat.XZ,
    ".zst": StreamFormat.ZSTD,
}


def _outer_encoder(
    stream: StreamFormat, level: object, block_size: int | None, call: str
) -> Encoder:
    if block_size is None:
        return stream_encoder(stream, level, call=call)
    return block_encoder(
        stream, level, check_block_size(block_size, call=call), call=call
    )


def _label(fmt: ArchiveFormat) -> str:
    """The format's name in a message. The constant's own name is ``SEVEN_Z``."""
    return "7z" if fmt == ArchiveFormat.SEVEN_Z else fmt.display_name


def _ending(fmt: ArchiveFormat) -> str:
    extension = fmt.file_extension()
    # A folder, for one, has no ending.
    return f".{extension}" if extension else fmt.display_name


def _readable_format(path: str) -> ArchiveFormat | None:
    """The format whose name ``path`` ends in, for a clear refusal of one that archivey
    reads and cannot write."""
    try:
        return coerce_archive_format(
            os.path.splitext(path)[1].lstrip("."), call="", allow_none=True
        )
    except ArchiveyUsageError:
        return None


def _format_from_name(
    dest: object, suffixes: Mapping[str, _FormatT], *, call: str
) -> _FormatT:
    path = destination_path(dest, call=call)
    if path is None:
        raise _UsageValueError(f"{call} needs format= when it writes to a stream.")
    name = os.path.basename(path).lower()
    for suffix in sorted(suffixes, key=len, reverse=True):
        # The suffix alone, as in ".tar", is a hidden file's whole name.
        if name.endswith(suffix) and name != suffix:
            return suffixes[suffix]
    raise _UsageValueError(
        f"{call} cannot tell the format from the name {quoted(os.path.basename(path))}."
        f" Pass format=, or use one of the endings {', '.join(suffixes)}."
    )


def create_archive(
    dest: str | PathLike[str] | BinaryIO,
    format: ArchiveFormat | str | None = None,
    *,
    compression: CompressionAlgorithm | str | None = None,
    level: int | Literal["fast", "default", "max"] = "default",
    block_size: int | None = None,
    overwrite: Literal["error", "replace"] = "error",
    reproducible: bool = False,
    config: ArchiveyConfig | None = None,
    on_diagnostic: OnDiagnostic | None = None,
) -> ArchiveWriter:
    """Start an archive at ``dest`` and return the :class:`ArchiveWriter` that fills it.

    For example::

        with create_archive("backup.tar.gz") as archive:
            archive.add_bytes("notes/hello.txt", b"hello\\n")

    ``dest`` is a path, or a writable binary stream, which is never closed or read, and
    sought only for a 7z. ``format`` is taken from the path's ending when left out; a
    stream needs it. The formats are ZIP, 7z, and TAR plain or with gzip, bzip2, xz or
    zstd compression. A 7z ends at its first bytes, so a stream that cannot seek, such
    as a pipe, raises :class:`~archivey.exceptions.StreamNotSeekableError` for it. A
    compressed TAR with no members looks like any compressed file, so reading it back
    takes ``open_archive(path, format="tar.gz")``.

    ``compression`` is a ZIP's method for members that name none of their own:
    ``"deflate"`` when left out, ``"stored"``, ``"bzip2"``, ``"lzma"`` or ``"zstd"``.
    Older tools read only the first two. For a 7z it is ``"lzma2"`` when left out, or
    ``"stored"``. A TAR refuses it, because its format already names the compression of
    the whole file.

    ``level`` is a number the compression method knows, or ``"fast"``, ``"default"`` or
    ``"max"``.

    ``block_size`` compresses a TAR in independent blocks of that many bytes. A reader
    that has listed the archive can then go to a member without decompressing what is
    before it. The listing itself still reads everything. See :func:`create_stream`.
    A 7z always has such blocks: files are compressed together up to that size, and a
    larger file is a run of them. Smaller blocks make reading one file cheaper and the
    archive larger. When left out it is four times the level's dictionary and at least
    16 MiB, which makes 32 MiB at the default level. A ZIP refuses it.

    ``overwrite`` says what to do when a file is already at the path: raise
    ``FileExistsError``, or ``"replace"`` it once the new archive is complete.

    ``reproducible`` removes what differs between two machines packing the same files:
    every time becomes ``SOURCE_DATE_EPOCH`` from the environment (1980-01-01 when
    unset), owners are cleared, and permissions become 0644 or 0755.

    ``config`` sets the diagnostic policy, and ``on_diagnostic`` is called with each
    diagnostic as it is recorded; see ``ArchiveWriter.diagnostics``.
    """
    call = "create_archive()"
    replace = coerce_overwrite(overwrite, call=call)
    check_bool(reproducible, call=f"{call} reproducible=")
    if config is not None:
        check_config(config, call=call)
    check_callable(on_diagnostic, call=f"{call} on_diagnostic=")
    config = config or ArchiveyConfig()
    destination_path(dest, call=call)
    fmt = coerce_archive_format(format, call=call, allow_none=True)
    if fmt is None:
        try:
            fmt = _format_from_name(dest, _ARCHIVE_SUFFIXES, call=call)
        except ArchiveyUsageError:
            path = destination_path(dest, call=call)
            fmt = None if path is None else _readable_format(path)
            if fmt is None:
                raise
    if (
        fmt.container == ContainerFormat.RAW_STREAM
        and fmt.stream in _STREAM_SUFFIXES.values()
    ):
        raise _UsageValueError(
            f"{fmt.display_name} holds one stream and no names. Use create_stream(), or "
            f"a TAR inside it, such as {quoted('tar.' + fmt.file_extension())}."
        )
    if fmt.container not in _WRITABLE:
        raise UnsupportedFeatureError(
            f"archivey cannot write {_ending(fmt)} files yet. It can write "
            f"{', '.join(dict.fromkeys(map(_ending, _ARCHIVE_SUFFIXES.values())))}."
        )
    method = CompressionAlgorithm.DEFLATE
    encoder: Encoder = StoredEncoder()
    if fmt.container == ContainerFormat.SEVEN_Z:
        methods = SevenZipWriteBackend.member_methods
        method = _member_method(compression, methods, call) or methods[0]
        resolve_level(method, level, call=call)
        if block_size is not None:
            check_block_size(block_size, call=call)
    elif fmt.container == ContainerFormat.ZIP:
        methods = ZipWriteBackend.member_methods
        method = _member_method(compression, methods, call) or method
        if block_size is not None:
            raise _UsageValueError(
                f"{call} takes no block_size= for a ZIP: each member can already be "
                f"read on its own."
            )
        # Fail now on a level or a library that is not there. Making a compressor to
        # find out would cost LZMA's 674 MB, which PyPy keeps until its next collection.
        resolve_level(method, level, call=call)
        if method == CompressionAlgorithm.ZSTD:
            zstd_module()
    else:
        if compression is not None:
            raise _tar_compression_error(call)
        # A plain TAR compresses nothing: any other level is a mistake worth naming.
        encoder = _outer_encoder(fmt.stream, level, block_size, call)
    destination = make_destination(dest, replace=replace, call=call)
    try:
        destination.open()
        output = EncodedOutput(destination, encoder)
        backend: WriteBackend
        if fmt.container == ContainerFormat.SEVEN_Z:
            destination.allow_patch(_label(fmt))
            backend = SevenZipWriteBackend(
                output,
                patch=destination.patch,
                method=method,
                level=level,
                block_size=block_size,
                reproducible=reproducible,
            )
        elif fmt.container == ContainerFormat.ZIP:
            backend = ZipWriteBackend(
                output,
                method=method,
                level=level,
                to_pipe=not destination.vanishes,
                naive_as_utc=reproducible,
            )
        else:
            backend = TarWriteBackend(output, naive_as_utc=reproducible)
        return ArchiveWriter._create(
            fmt, backend, output, config, on_diagnostic, reproducible=reproducible
        )
    except BaseException:
        destination.discard()
        raise


_WRITABLE: Final = (ContainerFormat.TAR, ContainerFormat.ZIP, ContainerFormat.SEVEN_Z)

#: What says that an archive can hold more than its members.
_UNLISTED = (
    DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING,
    DiagnosticCode.ARCHIVE_TRAILING_DATA,
    DiagnosticCode.ARCHIVE_UNLISTED_DATA,
    DiagnosticCode.ARCHIVE_UNREAD_SESSION,
)


@public_methods
class ArchiveWriter:
    """An archive being written. :func:`create_archive` makes one.

    Use it in a ``with`` block. Leaving the block finishes the archive; leaving it
    through an exception gives the archive up, as :meth:`abort` does.

    An error raised before a member's first byte is written, such as a refused name,
    leaves the writer usable. After a member failed part-way the archive cannot be
    completed any more: every later call raises :class:`~archivey.ArchiveyUsageError`,
    :meth:`close` included. So it is after any error of an :meth:`add_members` call that
    reads the file being replaced.

    A writer takes one call at a time.
    """

    _format: ArchiveFormat
    _name: str | None
    _config: ArchiveyConfig
    _collector: DiagnosticCollector
    _scope: DiagnosticScope
    _writer: MemberWriter
    #: What the readers report whose archives the new one replaces: each once, until the
    #: writer can finish nothing any more.
    _replaced: set[DiagnosticCollector]

    def __init__(self) -> None:
        raise _UsageTypeError("Call create_archive() to get an ArchiveWriter.")

    @classmethod
    def _create(
        cls,
        fmt: ArchiveFormat,
        backend: WriteBackend,
        output: EncodedOutput,
        config: ArchiveyConfig,
        on_diagnostic: OnDiagnostic | None,
        *,
        reproducible: bool,
    ) -> ArchiveWriter:
        self = object.__new__(cls)
        self._format = fmt
        self._name = output.destination.name
        self._config = config
        self._collector = DiagnosticCollector(
            policy=config.diagnostic_policy,
            max_retained=config.max_retained_diagnostic_references,
            on_diagnostic=on_diagnostic,
        )
        self._scope = self._collector.new_scope()
        self._replaced = set()
        self._writer = MemberWriter(
            backend,
            output,
            reproducible=reproducible,
            report_dropped=self._report_dropped,
            report_name=self._report_name,
        )
        return self

    @override
    def __repr__(self) -> str:
        return f"<ArchiveWriter {_label(self._format)} {self._name!r}>"

    @property
    def diagnostics(self) -> DiagnosticSummary:
        """What the archive could not hold: ``MEMBER_METADATA_DROPPED`` for a member
        that lost part of its description, and ``MEMBER_NOT_WRITTEN`` for one that
        :meth:`add_path` or :meth:`add_members` left out. ``MEMBER_SOURCE_GREW`` is for
        a file on disk that grew after it was listed. ``MEMBER_NAME_UNSAFE`` and
        ``MEMBER_NAME_DUPLICATE`` are for names that :meth:`add_members` kept.

        A :class:`~archivey.DiagnosticPolicy` that raises on the first two demands an
        archive that loses nothing. The raise comes before any of the member is written,
        so the writer stays usable. ``MEMBER_SOURCE_GREW`` is the exception: it is seen
        at the end of the file, so raising on it ends the archive."""
        return self._scope.summary()

    def _report_dropped(self, member: ArchiveMember, fields: tuple[str, ...]) -> None:
        with self._collector.inside(self._scope):
            self._collector.emit(
                code=DiagnosticCode.MEMBER_METADATA_DROPPED,
                message=(
                    f"{_label(self._format)} cannot hold {', '.join(fields)} of "
                    f"{quoted(member.name)}"
                ),
                context=MemberMetadataDroppedContext(
                    archive_name=self._name, member_name=member.name, fields=fields
                ),
            )

    def _report_name(
        self, member: ArchiveMember, unsafe: str | None, earlier: MemberType | None
    ) -> None:
        with self._collector.inside(self._scope):
            if unsafe is not None:
                self._collector.emit(
                    code=DiagnosticCode.MEMBER_NAME_UNSAFE,
                    message=(
                        f"The name {quoted(member.name)} is kept as the source has it, "
                        f"but {unsafe}"
                    ),
                    context=MemberNameUnsafeContext(
                        archive_name=self._name, member_name=member.name, reason=unsafe
                    ),
                )
            if earlier is not None:
                self._collector.emit(
                    code=DiagnosticCode.MEMBER_NAME_DUPLICATE,
                    message=(
                        f"The archive holds the name {quoted(member.name)} more than "
                        f"once"
                    ),
                    context=NameDuplicateContext(
                        archive_name=self._name,
                        member_name=member.name,
                        earlier_type=earlier.value,
                        member_type=member.type.value,
                    ),
                )

    def add_bytes(
        self,
        name: str,
        data: bytes | bytearray | memoryview,
        *,
        modified: datetime | None = None,
        mode: int | None = None,
        compression: CompressionAlgorithm | str | None = None,
        level: int | Literal["fast", "default", "max"] | None = None,
    ) -> None:
        """Add a file that holds ``data``.

        ``name`` separates folders with ``/``. An absolute name, one with a ``..`` part
        and one already in the archive are refused. Without ``modified`` the archive
        stores no time, rather than the current one; a TAR, which can't leave it out,
        says 1970-01-01. ``mode`` holds the permission bits, 0644 when left out.
        ``compression`` and ``level`` replace the archive's own for this member, which
        a ZIP and a 7z can do. In a 7z a member with another compression or level than
        the one before it starts a new block.
        """
        call = "add_bytes()"
        size, chunks = bytes_chunks(data, call=call)
        self._add_file(name, chunks, size, modified, mode, compression, level, call)

    def add_stream(
        self,
        name: str,
        stream: BinaryIO,
        *,
        size: int | None = None,
        modified: datetime | None = None,
        mode: int | None = None,
        compression: CompressionAlgorithm | str | None = None,
        level: int | Literal["fast", "default", "max"] | None = None,
    ) -> None:
        """Add a file from ``stream``, read to its end and left open.

        A TAR needs ``size``, because it is written before the data. So does a ZIP that
        goes to a stream when the member is stored. A stream that gives more or fewer
        bytes fails the archive. The other arguments are as in
        :meth:`add_bytes`.
        """
        call = "add_stream()"
        if not callable(getattr(stream, "read", None)) or isinstance(stream, type):
            raise _UsageTypeError(
                f"{call} takes a readable binary stream, but got "
                f"{describe_value(stream)}."
            )
        chunks = stream_chunks(stream, call=call)
        size = _checked_size(size, call)
        self._add_file(name, chunks, size, modified, mode, compression, level, call)

    def _add_file(
        self,
        name: str,
        chunks: Iterator[bytes],
        size: int | None,
        modified: datetime | None,
        mode: int | None,
        compression: CompressionAlgorithm | str | None,
        level: int | Literal["fast", "default", "max"] | None,
        call: str,
    ) -> None:
        if modified is not None:
            check_instance(modified, datetime, call=f"{call} modified=")
        member = ArchiveMember(
            type=MemberType.FILE,
            name=checked_name(name, is_dir=False, call=call),
            size=size,
            modified=modified,
            mode=_checked_mode(mode, call),
        )
        self._add(member, chunks, size, compression, level, call)

    def _add(
        self,
        member: ArchiveMember,
        chunks: Iterator[bytes],
        size: int | None,
        compression: CompressionAlgorithm | str | None,
        level: int | Literal["fast", "default", "max"] | None,
        call: str,
    ) -> None:
        method = None
        own = self._writer.backend.member_method
        if own is not None:
            method = _member_method(
                compression, self._writer.backend.member_methods, call
            )
            if level is not None:
                # Here, because the backend looks at no level for an empty member, a
                # folder or a link.
                resolve_level(method or own, level, call=call)
        elif compression is not None or level is not None:
            raise _tar_compression_error(call)
        if size is None and not self._writer.backend.unknown_size:
            raise _UsageValueError(
                f"{call} needs size= for {quoted(member.name)}: a TAR stores the size "
                f"before the data."
            )
        self._writer.add(
            member, chunks, size, compression=method, level=level, call=call
        )

    def add_member(
        self,
        member: ArchiveMember,
        data: bytes | bytearray | memoryview | BinaryIO | None = None,
        *,
        compression: CompressionAlgorithm | str | None = None,
        level: int | Literal["fast", "default", "max"] | None = None,
    ) -> None:
        """Add ``member`` with everything the format can hold of it.

        This is how folders, links and special files are added, and files with an owner
        or more than one time. A file needs ``data``, bytes or a stream, of
        ``member.size`` bytes. The size can be ``None`` for bytes. Nothing else takes
        data. A hard link's ``link_target`` is the name of a file already in the
        archive. The link is that file, so it gets the file's mode, owner and times; one
        of its own that differs counts as a field that is left out. The name follows the
        rules of :meth:`add_bytes`, and so do ``compression`` and ``level``.

        A member the format has no entry for, such as a socket in a TAR, raises
        :class:`~archivey.UnsupportedFeatureError` and leaves the writer usable. A field
        it cannot hold is left out and reported in ``diagnostics``.
        """
        call = "add_member()"
        check_instance(member, ArchiveMember, call=call)
        name = checked_name(
            member.name, is_dir=member.type is MemberType.DIRECTORY, call=call
        )
        _checked_mode(member.mode, call)
        _check_fields(member, call)
        if name != member.name:
            member = member.replace(name=name)
        if member.type is MemberType.FILE:
            if data is None:
                raise _UsageValueError(
                    f"{call} needs data for the file {quoted(name)}."
                )
            if callable(getattr(data, "read", None)):
                chunks = stream_chunks(cast("BinaryIO", data), call=call)
                size = member.size
            else:
                size, chunks = bytes_chunks(data, call=call)
                if member.size not in (None, size):
                    raise _UsageValueError(
                        f"{call} got {size} bytes for {quoted(name)}, whose size is "
                        f"{member.size}."
                    )
            self._add(member, chunks, size, compression, level, call)
            return
        if data is not None:
            raise _UsageValueError(
                f"{call} got data for {quoted(name)}, which is a {member.type.value}."
            )
        if member.is_link and not member.link_target:
            raise _UsageValueError(
                f"{call} needs a link_target for the link {quoted(name)}."
            )
        if member.type is MemberType.HARDLINK:
            # The name of a member, so it follows the same rules. A symlink's target is
            # a path of its own.
            target = checked_name(
                member.link_target, is_dir=False, call=call, what="link target"
            )
            if target != member.link_target:
                member = member.replace(link_target=target)
        self._add(member, iter(()), 0, compression, level, call)

    def add_path(
        self,
        path: str | PathLike[str],
        *,
        name: str | None = None,
        filter: MemberFilter | None = None,
        owners: bool = True,
        on_problem: Literal["stop", "continue"] = "stop",
    ) -> None:
        """Add a file or a folder of this machine, a folder with everything in it.

        ``name`` is its name in the archive: the last part of ``path`` when left out.
        ``name=""`` puts what a folder holds at the top of the archive. The members of a
        folder come in a fixed order, sorted by name.

        Symlinks are stored as links, and so is ``path`` itself when it is one and does
        not end in ``/``. A second name of the same file becomes a hard link in a TAR,
        and a second copy in a ZIP or a 7z. The archive being written is left out when
        it is inside the folder, and so is a socket, a pipe or a device that the format
        has no entry for; ``diagnostics`` lists both. A ``path`` that is itself the file
        the archive replaces is refused, because its contents would be lost.

        ``filter`` gets each member, named as in the archive, and returns it, a changed
        copy, or ``None`` to leave it out. A folder left out is not entered.

        ``owners=False`` stores no user and group. A TAR has them by default, names
        included, so one you publish shows your login name.

        ``on_problem`` says what a file or folder that cannot be read does. ``"stop"``
        raises its error. ``"continue"`` leaves it out and reports it in
        ``diagnostics``. An error once part of a file is written always ends the
        archive, also when the file got shorter. A file that grows, as a log does, is
        stored with the size it had when it was listed, and is reported.
        """
        call = "add_path()"
        source = destination_path(path, call=call)
        if source is None:
            raise _UsageTypeError(f"{call} takes a path, not a stream.")
        go_on = _goes_on(on_problem, call)
        check_bool(owners, call=f"{call} owners=")
        self._writer.check_open()
        folder, leaf = split_path(source)
        reader = DiskReader(folder, self._config, self._collector, owners=owners)
        try:
            member = None if leaf is None else reader.single(leaf)
            root = None
            if member is None:
                if leaf is not None:
                    reader = DiskReader(
                        source, self._config, self._collector, owners=owners
                    )
                root = reader.root_member()
        except OSError as exc:
            if not go_on:
                raise
            shown = ArchiveMember(type=MemberType.OTHER, name=name or source)
            self._report_skipped(shown, str(exc))
            return
        if name is None:
            base = default_name(source)
        elif name == "" and member is None:
            base = ""
        else:
            # A folder may be named with or without its final "/".
            base = checked_name(name, is_dir=member is None, call=call).rstrip("/")
        if not base and name is None:
            raise _UsageValueError(f"{call} needs name= for {quoted(source)}.")
        prefix = f"{base}/" if base else ""

        transfer = self._transfer(call, filter, go_on, names_from_archive=False)
        with self._collector.inside(self._scope):
            if member is not None:
                self._put_file(reader, transfer, member, base, typed=source)
                return
            assert root is not None
            if base:
                top = transfer.choose(_named(root, prefix))
                if top is None:
                    return
                transfer.put(root, top, None)
            if go_on:
                reader.on_unreadable = lambda folder, exc: self._report_skipped(
                    ArchiveMember(
                        type=MemberType.DIRECTORY, name=(prefix + folder) or "./"
                    ),
                    f"what it holds cannot be read: {exc}",
                )
            for member in reader._iter_members():
                kept = self._put_file(reader, transfer, member, prefix + member.name)
                if not kept and member.is_dir:
                    reader.left_out.add(member.name)

    def _put_file(
        self,
        reader: DiskReader,
        transfer: Transfer,
        member: ArchiveMember,
        name: str,
        *,
        typed: str = "",
    ) -> bool:
        """Returns whether the filter kept it. ``typed`` is the path the caller gave for
        this one file: it is refused when the archive replaces it. The output and what
        it replaces are left out when a folder holds them."""
        named = _named(member, name)
        own = self._is_own_output(reader, member)
        # Else it is the new archive itself, of which nothing is lost.
        replaced = (
            own and identity_of(member) != self._writer.output.destination.identity
        )
        if own and not (replaced and typed):
            self._report_own_output(named)
            return True
        kept = transfer.choose(named)
        if kept is None:
            return False
        if replaced:
            raise _UsageValueError(
                f"add_path() got {quoted(typed)}, which is the file that the new "
                f"archive replaces. Its contents would be lost. Leave it out, or write "
                f"the archive under another name."
            )

        def grown(size: int) -> None:
            with self._collector.inside(self._scope):
                self._collector.emit(
                    code=DiagnosticCode.MEMBER_SOURCE_GREW,
                    message=(
                        f"{quoted(name)} grew after it was listed. Only its first {size} "
                        f"bytes are in the archive"
                    ),
                    context=MemberSourceGrewContext(
                        archive_name=self._name, member_name=name, stored_size=size
                    ),
                )

        transfer.put(member, kept, lambda: reader.data(member, grown))
        return True

    def add_members(
        self,
        reader: ForwardArchiveReader,
        members: MemberSelector = None,
        *,
        filter: MemberFilter | None = None,
        limits: ExtractionLimits | None = None,
        on_problem: Literal["stop", "continue"] = "stop",
    ) -> None:
        """Add the members of another archive, which converts it.

        For example::

            with (
                archivey.open_archive("old.7z") as reader,
                create_archive("new.tar.zst") as archive,
            ):
                archive.add_members(reader)

        ``reader`` is any open archive. Its data is read once, in the archive's own
        order. ``members`` and ``filter`` choose and change members as in
        :meth:`~archivey.ForwardArchiveReader.extract_all`. Names are kept as the
        archive has them, unsafe and repeated ones too, and those are reported.

        A hard link becomes a copy in a ZIP. When its data has gone by in the pass, the
        copy goes at the end, or is a problem on a ``streaming=True`` reader.

        ``limits`` stops an archive that expands to too much, by default at
        ``ArchiveyConfig.extraction_limits``. ``on_problem`` is as in :meth:`add_path`.
        What the new format cannot hold is reported in ``diagnostics``.

        When the new archive replaces the file that ``reader`` reads, a member that
        cannot be read or that the format cannot hold always stops the call, so that
        its only copy stays. One that ``members`` or ``filter`` leaves out does not. A
        reader that salvages is refused there, because it can miss data. So is an
        archive that seems cut short or holds data it does not list. For a nested
        archive, both hold for each archive around it too. After any error of such a
        call the new archive cannot be finished.

        On a damaged archive that ``reader`` salvages, ``on_problem="continue"`` adds
        every member that salvage finds, and then raises the damage. Catch that error
        inside the ``with`` block to finish the new archive. Members can have wrong
        contents then with no error of their own, so read the archive once first and
        choose: the Writing page has the recipe.
        """
        call = "add_members()"
        if not isinstance(reader, ForwardArchiveReader):
            raise _UsageTypeError(
                f"{call} takes an open archive, but got {describe_value(reader)}."
            )
        self._writer.check_open()
        replaced = self._replaced_readers(reader)
        # Before anything else can fail, so that every error below ends the writer.
        self._replaced.update(above._diagnostics_collector for above in replaced)
        try:
            if limits is not None:
                check_extraction_limits(limits, call=call)
            self._copy_members(
                reader,
                members,
                call,
                filter,
                limits or self._config.extraction_limits,
                _goes_on(on_problem, call),
                replaced=replaced,
            )
        except BaseException as exc:
            if replaced:
                # Else a caller that catches this could still finish the archive, over
                # members that it lacks.
                self._writer.give_up(exc)
                self._forget_replaced()
            raise

    def _copy_members(
        self,
        reader: ForwardArchiveReader,
        members: MemberSelector,
        call: str,
        filter: MemberFilter | None,
        limits: ExtractionLimits,
        go_on: bool,
        *,
        replaced: list[BaseArchiveReader],
    ) -> None:
        if any(above._salvage_mode.enabled for above in replaced):
            raise _UsageValueError(
                f"{call} cannot replace an archive that is being salvaged: what "
                f"salvage does not find would be lost. Write the new archive under "
                f"another name."
            )
        if (
            reader.format.container == ContainerFormat.ZIP
            and reader.info.cost.stream_capability is StreamCapability.FORWARD_ONLY
        ):
            raise UnsupportedFeatureError(
                "A ZIP read from a pipe says only at its end which members are links or "
                "folders, too late to write them. Save it to a file, or open it with "
                "open_pipe(allow_temp_copy=True)."
            )
        random = None
        if isinstance(reader, BaseArchiveReader) and not reader._streaming:
            random = reader
        if random is not None and (
            random.info.cost.listing_cost is ListingCost.INDEXED
        ):
            # Some formats keep a link's target in its data, which only the full
            # listing reads. A TAR has it in the pass, and listing it reads it all.
            listed = random.members_report()
            if not (random._salvage_mode.enabled and go_on):
                # Only a salvaging pass that goes on adds what there is before it
                # raises.
                listed.raise_for_failure()
            if members is None and filter is None:
                # Nothing chooses among them, so the total is known before any work.
                check_total(listed, limits)
        transfer = self._transfer(
            call,
            filter,
            go_on,
            names_from_archive=True,
            limits=limits,
            only_copy=bool(replaced),
        )
        late: list[tuple[ArchiveMember, ArchiveMember]] = []
        damage: list[CorruptionError] = []
        source: Iterable[tuple[ArchiveMember, ArchiveStream | None]]
        source = reader.stream_members(members)
        if random is not None and random._salvage_mode.enabled and go_on:
            source = _until_damage(source, damage)
        with self._collector.inside(self._scope):
            for member, stream in source:
                if self._is_own_output(reader, member):
                    self._report_own_output(member)
                    continue
                kept = transfer.choose(member)
                if kept is None:
                    continue
                if (
                    member.type is MemberType.HARDLINK
                    and random is not None
                    and not transfer.can_link(data_key(member))
                ):
                    late.append((member, kept))
                    continue
                data = None
                if stream is not None:
                    data = functools.partial(_stream_data, member, stream, call)
                transfer.put(member, kept, data)
            for member, kept in late:
                assert random is not None
                # Opened by put(), where a link to nothing is this member's problem
                # alone.
                transfer.put(
                    member, kept, functools.partial(_open_data, random, member, call)
                )
        if damage:
            raise damage[0]
        self._check_nothing_unlisted()

    def _transfer(
        self,
        call: str,
        filter: MemberFilter | None,
        go_on: bool,
        *,
        names_from_archive: bool,
        limits: ExtractionLimits | None = None,
        only_copy: bool = False,
    ) -> Transfer:
        return Transfer(
            self._writer,
            call=call,
            filter=filter,
            go_on=go_on,
            names_from_archive=names_from_archive,
            report_skipped=self._report_skipped,
            report_dropped=self._report_dropped,
            limits=limits,
            only_copy=only_copy,
        )

    def _replaced_readers(
        self, reader: ForwardArchiveReader
    ) -> list[BaseArchiveReader]:
        """The readers whose archives are lost when the new one replaces a file that
        ``reader`` reads, any volume of a set included: ``reader`` and those around it,
        up to the one that reads the file. Empty when it replaces none."""
        readers: list[BaseArchiveReader] = []
        lost = 0
        above = reader if isinstance(reader, BaseArchiveReader) else None
        while above is not None:
            readers.append(above)
            source = above._source
            if source is not None and any(
                map(self._writer.output.destination.replaces, source.files())
            ):
                lost = len(readers)
            above = above._nest_outer or above._nest_parent
        return readers[:lost]

    def _check_nothing_unlisted(self) -> None:
        """Refuse to replace an archive that a reader says can hold more than it
        lists."""
        found = {
            code for collector in self._replaced for code in collector.snapshot().counts
        }
        unlisted = [code.value for code in _UNLISTED if code in found]
        if unlisted:
            raise UnsupportedFeatureError(
                f"The archive seems cut short or holds data that is not listed "
                f"({', '.join(unlisted)}). The new archive replaces it, so that "
                f"data would be lost. Write the new archive under another name."
            )

    def _is_own_output(
        self, reader: ForwardArchiveReader, member: ArchiveMember
    ) -> bool:
        if not isinstance(reader, DirectoryReader):
            return False
        path = os.path.join(reader._root, member.name)
        return self._writer.output.destination.is_own(identity_of(member), path)

    def _report_own_output(self, member: ArchiveMember) -> None:
        self._report_skipped(member, "it is the archive being written", failed=False)

    def _report_skipped(
        self, member: ArchiveMember, reason: str, *, failed: bool = True
    ) -> None:
        with self._collector.inside(self._scope):
            self._collector.emit(
                code=DiagnosticCode.MEMBER_NOT_WRITTEN,
                message=f"Left out {quoted(member.name)}: {reason}",
                context=MemberNotWrittenContext(
                    archive_name=self._name,
                    member_name=member.name,
                    reason=reason,
                    failed=failed,
                ),
            )

    def close(self) -> None:
        """Finish the archive. The file appears at its path only now.

        Raises :class:`~archivey.ArchiveyUsageError` when a member failed part-way: the
        archive was given up then. Raises :class:`~archivey.UnsupportedFeatureError`
        when an archive that this one replaces has turned out by then to hold data it
        does not list, as in :meth:`add_members`. A second call does nothing."""
        try:
            if self._writer.is_open:
                # Again: a reader around the one that was added can still have been in
                # its own pass then.
                self._check_nothing_unlisted()
            self._writer.close()
        except UnsupportedFeatureError as exc:
            self._writer.give_up(exc)
            raise
        finally:
            self._forget_replaced()

    def abort(self) -> None:
        """Give the archive up. A path keeps what it had before; a stream is left with
        an archive that readers refuse. Does nothing after :meth:`close`."""
        self._writer.abort()
        self._forget_replaced()

    def _forget_replaced(self) -> None:
        # A call that was refused, because another one runs, leaves the writer open.
        if not self._writer.is_open:
            self._replaced.clear()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            self.abort()
            return
        try:
            self.close()
        except BaseException:
            # An interrupt can come before ``close`` is far enough to clean up itself.
            self.abort()
            raise

    def __del__(self) -> None:
        writer = getattr(self, "_writer", None)
        if writer is not None:
            writer.warn_unclosed(self)


def _named(member: ArchiveMember, name: str) -> ArchiveMember:
    return member.replace(name=name, raw_name=None)


class _StreamPieces:
    """An archive member's data, as :class:`Transfer` takes it."""

    def __init__(self, stream: ArchiveStream, call: str) -> None:
        self._stream = stream
        self._call = call

    def __iter__(self) -> Iterator[bytes]:
        return stream_chunks(self._stream, call=self._call)

    def close(self) -> None:
        self._stream.close()


def _until_damage(
    source: Iterable[tuple[ArchiveMember, ArchiveStream | None]],
    damage: list[CorruptionError],
) -> Iterator[tuple[ArchiveMember, ArchiveStream | None]]:
    """``source``, with the error that ends a salvaging pass put in ``damage``: the
    hard links that became copies are still to be written."""
    try:
        yield from source
    except CorruptionError as exc:
        damage.append(exc)


def _stream_data(
    member: ArchiveMember, stream: ArchiveStream, call: str
) -> tuple[int | None, _StreamPieces]:
    # A hard link is another name for the data: its own size is 0, and the stream
    # knows the size of what it reads. So does it for a file listed with no size.
    size = (
        stream.size
        if member.size is None or member.type is MemberType.HARDLINK
        else member.size
    )
    return size, _StreamPieces(stream, call)


def _open_data(
    reader: BaseArchiveReader, member: ArchiveMember, call: str
) -> tuple[int | None, _StreamPieces]:
    target = member.link_target_member
    if target is not None and target.type is not MemberType.FILE:
        # ``open()`` would call this the caller's mistake.
        raise UnsupportedFeatureError(
            f"{quoted(member.name)} is a hard link to {quoted(target.name)}, which is "
            f"not a file",
            member_name=member.name,
        )
    return _stream_data(member, reader.open(member), call)


def _goes_on(on_problem: object, call: str) -> bool:
    choice = coerce_enum(on_problem, OnProblem, call=call, param="on_problem=")
    if choice not in (OnProblem.STOP, OnProblem.CONTINUE):
        raise _UsageValueError(
            f'{call} takes on_problem="stop" or "continue", but got {choice.value!r}.'
        )
    return choice is OnProblem.CONTINUE


def _tar_compression_error(call: str) -> ArchiveyUsageError:
    return _UsageValueError(
        f"{call} takes no compression of a member's own for a TAR, which is compressed "
        f'as a whole. Choose it with the format, such as format="tar.gz".'
    )


def _member_method(
    value: object, methods: tuple[CompressionAlgorithm, ...], call: str
) -> CompressionAlgorithm | None:
    if value is None:
        return None
    if not isinstance(value, (str, CompressionAlgorithm)):
        raise _UsageTypeError(
            f"{call} takes a compression method, but got {describe_value(value)}."
        )
    for method in methods:
        if value == method or value == method.value:
            return method
    raise _UsageValueError(
        f"{call} takes {', '.join(repr(m.value) for m in methods)} for compression=, "
        f"but got {value!r}."
    )


_FIELD_TYPES: dict[type, tuple[str, ...]] = {
    datetime: ("a datetime", "modified", "accessed", "created", "ctime"),
    int: ("an int", "size", "uid", "gid", "windows_attrs"),
    str: ("a str", "uname", "gname", "comment", "link_target"),
}


def _check_fields(member: ArchiveMember, call: str) -> None:
    """Refuse a field of a wrong type here, by its name."""
    for kind, (article, *fields) in _FIELD_TYPES.items():
        for field in fields:
            value = getattr(member, field)
            if value is not None and not isinstance(value, kind):
                raise _UsageTypeError(
                    f"{call} takes {article} or None as the member's {field}, "
                    f"but got {describe_value(value)}."
                )


def _checked_mode(mode: object, call: str) -> int | None:
    if mode is None:
        return None
    if not isinstance(mode, int) or isinstance(mode, bool):
        raise _UsageTypeError(
            f"{call} takes an int mode, but got {describe_value(mode)}."
        )
    if not 0 <= mode <= 0o7777:
        raise _UsageValueError(
            f"{call} takes permission bits from 0 to 0o7777 for mode, but got {mode:#o}."
        )
    return mode


def _checked_size(size: object, call: str) -> int | None:
    if size is None:
        return None
    if not isinstance(size, int) or isinstance(size, bool):
        raise _UsageTypeError(
            f"{call} takes an int size, but got {describe_value(size)}."
        )
    if size < 0:
        raise _UsageValueError(f"{call} got a negative size, {size}.")
    return size


def create_stream(
    dest: str | PathLike[str] | BinaryIO,
    format: ArchiveFormat | StreamFormat | str | None = None,
    *,
    level: int | Literal["fast", "default", "max"] = "default",
    block_size: int | None = None,
    overwrite: Literal["error", "replace"] = "error",
) -> BinaryIO:
    """Start a compressed file at ``dest`` and return a stream to write the data to.

    For example::

        with create_stream("log.txt.zst") as out:
            shutil.copyfileobj(source, out)

    The formats are gzip, bzip2, xz and zstd. The arguments are those of
    :func:`create_archive`.

    ``block_size`` compresses the data in independent blocks of that many bytes, from
    4096 to 2**30, so that a reader can start in the middle. The file is a little larger
    and any tool still reads it whole. gzip blocks of up to 65280 bytes are BGZF, as
    ``bgzip`` writes; larger ones are held in memory until they end. zstd gets the table
    of the Seekable Zstandard format. bzip2 refuses ``block_size``, because it always
    compresses in blocks.

    Closing the stream finishes the file; ``dest`` itself is left open when it is a
    stream. Leaving the ``with`` block through an exception gives the file up. Wrap the
    result in ``io.TextIOWrapper`` only outside such a block: the wrapper closes the
    stream before the block sees the exception, which finishes the file.
    """
    call = "create_stream()"
    replace = coerce_overwrite(overwrite, call=call)
    destination_path(dest, call=call)
    if format is None:
        path = destination_path(dest, call=call)
        ending = os.path.splitext(path or "")[1].lower()
        if ending in _ARCHIVE_SUFFIXES and ending not in _STREAM_SUFFIXES:
            # A ".tgz" that holds no TAR would open in no tool.
            raise _UsageValueError(
                f"{call} compresses one stream, and {quoted(ending)} names an archive. "
                f"Use create_archive(), or pass format= if the data is an archive "
                f"already."
            )
        stream = _format_from_name(dest, _STREAM_SUFFIXES, call=call)
    else:
        fmt = coerce_stream_or_archive_format(format, call=call)
        if isinstance(fmt, ArchiveFormat):
            if fmt.container != ContainerFormat.RAW_STREAM:
                raise _UsageValueError(
                    f"{call} writes one compressed stream. Use create_archive() for "
                    f"{fmt.display_name}."
                )
            fmt = fmt.stream
        assert fmt is not None  # Only None gives None.
        stream = fmt
    if stream == StreamFormat.UNCOMPRESSED:
        raise _UsageValueError(f"{call} needs a compressed format.")
    encoder = _outer_encoder(stream, level, block_size, call)
    destination = make_destination(dest, replace=replace, call=call)
    try:
        destination.open()
        compressed = _CompressedStream(EncodedOutput(destination, encoder))
        return cast("BinaryIO", compressed)
    except BaseException:
        destination.discard()
        raise


class _CompressedStream(io.BufferedIOBase):
    """What :func:`create_stream` returns."""

    def __init__(self, output: EncodedOutput) -> None:
        self._failure: BaseException | None = None
        self._size = 0
        self._output = output
        self.name = output.destination.name
        #: Whether the output was finished or given up. Set only after either, so that
        #: ``__del__`` gives it up when an interrupt cut that short.
        self._ended = False

    @override
    def writable(self) -> bool:
        return True

    @override
    def write(self, data: Any, /) -> int:
        if self._failure is not None:
            self._refuse()
        if self._ended:
            raise ValueError("write to closed file")
        size, chunks = bytes_chunks(data, call="write()")
        try:
            for chunk in chunks:
                self._output.write(chunk)
        except BaseException as exc:
            self._give_up(exc)
            raise
        self._size += size
        return size

    @override
    def tell(self) -> int:
        """How many bytes were written to this stream, before compression."""
        return self._size

    def _refuse(self) -> None:
        raise ArchiveyUsageError(
            "Writing this stream failed, so its file cannot be completed. Start a new "
            "one."
        ) from self._failure

    def _give_up(self, reason: BaseException | None) -> None:
        self._failure = reason
        if not self._ended:
            self._output.abandon()
            self._ended = True

    @override
    def close(self) -> None:
        if self._failure is not None and not self.closed:
            super().close()
            self._refuse()
        if not self._ended:
            try:
                self._output.finish()
                self._ended = True
            except BaseException as exc:
                self._give_up(exc)
                super().close()
                raise
        super().close()

    @override
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            self._give_up(None)
            super().close()
            return
        self.close()

    @override
    def __del__(self) -> None:
        # The base class would close the stream, and so finish a file nobody finished.
        if getattr(self, "_ended", True):
            return
        warnings.warn(f"unclosed {self!r}", ResourceWarning, source=self)
        self._give_up(None)
        super().close()
