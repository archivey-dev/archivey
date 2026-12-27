"""Create archives and compressed files.

**Experimental.** Every name in this module is outside the stability policy: any release
may change or remove it, a patch release included, with no deprecation warning first.

:func:`create_archive` starts a ZIP or a TAR, plain or compressed, and returns an
:class:`ArchiveWriter` to add members to. :func:`create_stream` compresses one stream of
bytes (gzip, bzip2, xz or zstd).

Both write to a path or to a binary stream such as a pipe, and both follow the same rule
on failure: output that looks complete is complete. A path gets its file only when
everything was written, so a failed write leaves an older file there untouched. A stream
is left with output that readers refuse.

The same calls give the same bytes. Nothing written holds the current time, the user or
the machine, with one exception: a time without a zone is read as this machine's local
time. Give a time with a zone, or ``reproducible=True``, where that matters. Compressed
bytes do depend on the version of the compression library.
"""

from __future__ import annotations

import io
import os
import warnings
from collections.abc import Iterator, Mapping
from datetime import datetime
from os import PathLike
from types import TracebackType
from typing import Any, BinaryIO, Final, Literal, Self, TypeVar, cast

from archivey.config import ArchiveyConfig
from archivey.diagnostics import (
    DiagnosticCode,
    DiagnosticSummary,
    OnDiagnostic,
)
from archivey.exceptions import (
    ArchiveyUsageError,
    UnsupportedFeatureError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.arg_checks import (
    check_bool,
    check_callable,
    check_config,
    check_instance,
    describe_value,
)
from archivey.internal.diagnostic_contexts import MemberMetadataDroppedContext
from archivey.internal.diagnostics_collector import DiagnosticCollector, DiagnosticScope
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
    open_destination,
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
from archivey.internal.writing.tar import TarWriteBackend
from archivey.internal.writing.writer import MemberWriter, bytes_chunks, stream_chunks
from archivey.internal.writing.zip import METHODS, ZipWriteBackend
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    CompressionAlgorithm,
    ContainerFormat,
    MemberType,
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

    ``dest`` is a path, or a writable binary stream, which is never closed, sought or
    read. ``format`` is taken from the path's ending when left out; a stream needs it.
    The formats are ZIP, and TAR plain or with gzip, bzip2, xz or zstd compression. A
    compressed TAR with no members looks like any compressed file, so reading it back
    takes ``open_archive(path, format="tar.gz")``.

    ``compression`` is a ZIP's method for members that name none of their own:
    ``"deflate"`` when left out, ``"stored"``, ``"bzip2"``, ``"lzma"`` or ``"zstd"``.
    Older tools read only the first two. A TAR refuses it, because its format already
    names the compression of the whole file.

    ``level`` is a number the compression method knows, or ``"fast"``, ``"default"`` or
    ``"max"``.

    ``block_size`` compresses a TAR in independent blocks of that many bytes. A reader
    that has listed the archive can then go to a member without decompressing what is
    before it. The listing itself still reads everything. See :func:`create_stream`.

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
    if fmt.container == ContainerFormat.RAW_STREAM:
        raise _UsageValueError(
            f"{fmt.display_name} holds one stream and no names. Use create_stream(), or "
            f"a TAR inside it, such as {quoted('tar.' + fmt.file_extension())}."
        )
    if fmt.container not in (ContainerFormat.TAR, ContainerFormat.ZIP):
        raise UnsupportedFeatureError(
            f"archivey cannot write {_ending(fmt)} files yet. It can write "
            f"{', '.join(dict.fromkeys(map(_ending, _ARCHIVE_SUFFIXES.values())))}."
        )
    method = CompressionAlgorithm.DEFLATE
    if fmt.container == ContainerFormat.ZIP:
        method = _zip_method(compression, call) or method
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
        encoder: Encoder = StoredEncoder()
    else:
        if compression is not None:
            raise _tar_compression_error(call)
        # A plain TAR compresses nothing: any other level is a mistake worth naming.
        encoder = _outer_encoder(fmt.stream, level, block_size, call)
    output = EncodedOutput(open_destination(dest, replace=replace, call=call), encoder)
    try:
        backend: WriteBackend
        if fmt.container == ContainerFormat.ZIP:
            backend = ZipWriteBackend(
                output,
                method=method,
                level=level,
                to_pipe=not output.destination.vanishes,
                naive_as_utc=reproducible,
            )
        else:
            backend = TarWriteBackend(output, naive_as_utc=reproducible)
        return ArchiveWriter._create(
            fmt, backend, output, config, on_diagnostic, reproducible=reproducible
        )
    except BaseException:
        output.destination.discard()
        raise


class ArchiveWriter:
    """An archive being written. :func:`create_archive` makes one.

    Use it in a ``with`` block. Leaving the block finishes the archive; leaving it
    through an exception gives the archive up, as :meth:`abort` does.

    An error raised before a member's first byte is written, such as a refused name,
    leaves the writer usable. After a member failed part-way the archive cannot be
    completed any more: every later call raises :class:`~archivey.ArchiveyUsageError`,
    :meth:`close` included.

    A writer takes one call at a time.
    """

    _format: ArchiveFormat
    _name: str | None
    _config: ArchiveyConfig
    _collector: DiagnosticCollector
    _scope: DiagnosticScope
    _writer: MemberWriter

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
        self._writer = MemberWriter(
            backend,
            output,
            reproducible=reproducible,
            report_dropped=self._report_dropped,
        )
        return self

    @override
    def __repr__(self) -> str:
        return f"<ArchiveWriter {self._format.display_name} {self._name!r}>"

    @property
    def diagnostics(self) -> DiagnosticSummary:
        """What the archive could not hold: ``MEMBER_METADATA_DROPPED`` for a member
        that lost part of its description. A :class:`~archivey.DiagnosticPolicy` that
        raises on it demands an archive that loses nothing."""
        return self._scope.summary()

    def _report_dropped(self, member: ArchiveMember, fields: tuple[str, ...]) -> None:
        with self._collector.inside(self._scope):
            self._collector.emit(
                code=DiagnosticCode.MEMBER_METADATA_DROPPED,
                message=(
                    f"{self._format.display_name} cannot hold {', '.join(fields)} of "
                    f"{quoted(member.name)}"
                ),
                context=MemberMetadataDroppedContext(
                    archive_name=self._name, member_name=member.name, fields=fields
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
        only a ZIP can do.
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
        if self._writer.backend.member_compression:
            method = _zip_method(compression, call)
            if method is not None and level is not None:
                resolve_level(method, level, call=call)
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

    def close(self) -> None:
        """Finish the archive. The file appears at its path only now.

        Raises :class:`~archivey.ArchiveyUsageError` when a member failed part-way: the
        archive was given up then. A second call does nothing."""
        self._writer.close()

    def abort(self) -> None:
        """Give the archive up. A path keeps what it had before; a stream is left with
        an archive that readers refuse. Does nothing after :meth:`close`."""
        self._writer.abort()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc_type is None:
            self.close()
        else:
            self.abort()

    def __del__(self) -> None:
        writer = getattr(self, "_writer", None)
        if writer is not None:
            writer.warn_unclosed(self)


def _tar_compression_error(call: str) -> ArchiveyUsageError:
    return _UsageValueError(
        f"{call} takes no compression of a member's own for a TAR, which is compressed "
        f'as a whole. Choose it with the format, such as format="tar.gz".'
    )


def _zip_method(value: object, call: str) -> CompressionAlgorithm | None:
    if value is None:
        return None
    if not isinstance(value, (str, CompressionAlgorithm)):
        raise _UsageTypeError(
            f"{call} takes a compression method, but got {describe_value(value)}."
        )
    for method in METHODS:
        if value == method or value == method.value:
            return method
    raise _UsageValueError(
        f"{call} takes {', '.join(repr(m.value) for m in METHODS)} for compression=, "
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
    output = EncodedOutput(open_destination(dest, replace=replace, call=call), encoder)
    return cast("BinaryIO", _CompressedStream(output))


class _CompressedStream(io.BufferedIOBase):
    """What :func:`create_stream` returns."""

    def __init__(self, output: EncodedOutput) -> None:
        self._ended = False
        self._failure: BaseException | None = None
        self._size = 0
        self._output = output
        self.name = output.destination.name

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
            self._ended = True
            self._output.abandon()

    @override
    def close(self) -> None:
        if self._failure is not None and not self.closed:
            super().close()
            self._refuse()
        if not self._ended:
            self._ended = True
            try:
                self._output.finish()
            except BaseException as exc:
                self._failure = exc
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
