"""Shared open / track-io helpers for CLI verbs."""

from __future__ import annotations

import errno
import io
import os
import stat
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from archivey import detect_format, open_archive, open_pipe
from archivey.cli.errors import CliError
from archivey.cli.exit_codes import EXIT_USAGE
from archivey.cli.format import SalvageFind, format_format_label
from archivey.cli.progress import ProgressCallback
from archivey.cli.sources import is_remote, resolve_archive, shown_archive
from archivey.config import DEFAULT_ARCHIVEY_CONFIG, ArchiveyConfig, PasswordInput
from archivey.diagnostics import (
    Diagnostic,
    DiagnosticCode,
    DiagnosticGroup,
    DiagnosticSummary,
    OnDiagnostic,
)
from archivey.exceptions import StreamNotSeekableError

# The one internal import in the CLI, allowlisted in tests/test_cli_uses_public_api.py:
# --track-io is a debugging aid for the library, and IO measurement is not public API.
from archivey.internal.measurement import enable_measurement, io_stats
from archivey.reader import ForwardArchiveReader
from archivey.terminal import display_path
from archivey.types import (
    ArchiveFormat,
    ContainerFormat,
    OnSourceRead,
)

# Codes saying a digest went unchecked: the bytes were read but nothing confirmed them,
# so the run is not a clean verification. Archive-level digests count too, such as
# a gzip trailer past the trailing-data scan bound.
UNVERIFIED_CODES = (
    DiagnosticCode.DIGEST_UNVERIFIABLE,
    DiagnosticCode.ENCRYPTED_MEMBER_UNVERIFIED,
)

# Codes saying the archive is damaged or possibly incomplete, though no member failed.
# ``VerifyReport.ok`` is false for them too. Two kinds are left out, because
# ``archivey test`` judges them itself: an unchecked digest (above) is not verified, and
# a link without a target goes to ``test_cmd._link_needs_verification``, which fails it
# unless the archive never recorded one. ``convert --salvage`` counts neither as damage.
DAMAGE_CODES = tuple(
    code
    for code in DiagnosticCode
    if code.group is DiagnosticGroup.DAMAGE
    and code not in UNVERIFIED_CODES
    and code is not DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE
)


def has_signs_of_damage(diagnostics: DiagnosticSummary) -> bool:
    """Whether a diagnostic says that the archive is damaged, though nothing failed."""
    return any(diagnostics.counts.get(code) for code in DAMAGE_CODES)


# The codes salvage marks a member it found with; the context names the member.
_FOUND_CODES = frozenset(
    {
        DiagnosticCode.MEMBER_FOUND_BY_SCAN,
        DiagnosticCode.MEMBER_NAME_UNKNOWN,
        DiagnosticCode.MEMBER_HIDDEN,
    }
)


def salvage_finds() -> tuple[dict[int, SalvageFind], OnDiagnostic]:
    """The members salvage found (``--salvage``), by member id, with how it found each,
    and the ``on_diagnostic`` that fills it as the archive is read.

    Taken from the callback, which sees every record: the reader keeps only a capped
    number.
    """
    found: dict[int, SalvageFind] = {}

    def note_found(diagnostic: Diagnostic) -> None:
        context = diagnostic.context
        if diagnostic.code in _FOUND_CODES and context.member_id is not None:
            found.setdefault(
                context.member_id,
                SalvageFind(
                    str(context.to_dict()["method"]),
                    name_unknown=diagnostic.code is DiagnosticCode.MEMBER_NAME_UNKNOWN,
                ),
            )

    return found, note_found


def require_archive(archive: str, stdin: BinaryIO | None) -> None:
    """Refuse an empty archive argument, and ``-`` when there is no standard input.

    Call it on the string the user typed, before any ``Path()``: ``Path("")`` is
    ``Path(".")``.
    """
    reject_empty_path(archive, arg="archive")
    if archive == "-" and stdin is None:
        # fd 0 closed or detached.
        raise CliError("no standard input to read the archive from", code=EXIT_USAGE)


def outer_format(
    archive: str,
    *,
    stdin: BinaryIO | None,
    config: ArchiveyConfig | None,
    verb: str,
) -> ArchiveFormat:
    """The format that opens only ``archive``'s compression layer, for ``--outer``.

    A compressed tar gives its single-file format (``.tar.gz`` → GZ), so the reader
    presents the tar itself as its one member; a single compressed file is returned
    unchanged. ``verb`` completes the "leave out --outer to …" advice.
    """
    require_archive(archive, stdin)
    source: Any
    if archive == "-" and stdin is not None:
        source, shown, read_once = stdin, "stdin", not stdin_can_seek(stdin)
    else:
        source, shown = resolve_archive(archive), shown_archive(archive)
        remote = is_remote(archive)
        if not remote and os.path.isdir(archive):
            raise outer_directory_error(shown)
        read_once = not remote and is_read_once(archive)
    if read_once:
        # Detecting the format reads the start of the pipe, and the open after it
        # would not see those bytes again.
        raise CliError(
            f"--outer: {shown} can be read only once; use "
            f"'archivey cat --outer' to decompress a pipe",
            code=EXIT_USAGE,
        )
    # Every content probe runs, as open_stream's detection does for cat --outer: the
    # flag says the source is a compressed stream, so a probe only says which codec.
    probing = replace(config or DEFAULT_ARCHIVEY_CONFIG, always_probe_content=True)
    fmt = detect_format(source, config=probing).format
    if fmt.outer_stream is None:
        raise no_compression_layer(shown, fmt, verb=verb)
    return ArchiveFormat(ContainerFormat.RAW_STREAM, fmt.outer_stream)


def refuse_outer_selection(
    patterns: list[str], exclude: list[str], *, verb: str
) -> None:
    """``--outer`` takes the whole stream: member patterns or ``--exclude`` are usage
    errors. ``verb`` is what the verb does with the stream (``writes``, ``tests``)."""
    if patterns or exclude:
        raise CliError(
            f"--outer {verb} the whole decompressed stream; it takes no member "
            "patterns or --exclude",
            code=EXIT_USAGE,
        )


def outer_format_for(
    archive: str,
    patterns: list[str],
    exclude: list[str],
    *,
    stdin: BinaryIO | None,
    config: ArchiveyConfig | None,
    verb: str,
) -> ArchiveFormat:
    """:func:`outer_format` for ``extract`` and ``test``, which take patterns too."""
    refuse_outer_selection(patterns, exclude, verb=f"{verb}s")
    return outer_format(archive, stdin=stdin, config=config, verb=verb)


def outer_directory_error(shown: str) -> CliError:
    """The usage error for ``--outer`` on a directory, naming the CLI's view of it."""
    return CliError(
        f"--outer: {shown} is a directory, which has no compression layer",
        code=EXIT_USAGE,
    )


def no_compression_layer(shown: str, fmt: ArchiveFormat, *, verb: str) -> CliError:
    """The error for ``--outer`` on a container with nothing to decompress."""
    return CliError(
        f"--outer: {shown} is a {format_format_label(fmt)} archive, which has no "
        f"compression layer to remove; leave out --outer to {verb} its members"
    )


def reject_empty_path(value: str, *, arg: str) -> None:
    """Refuse an empty path argument as a usage error.

    ``Path("")`` is ``Path(".")``, so an unset shell variable (``"$ARCHIVE"``,
    ``-d "$OUT"``) would otherwise read or extract into the working directory. The
    library refuses an empty string too (an ``ArchiveyUsageError`` that is also a
    ``ValueError``), and the CLI turns the path into a ``Path`` before the library sees
    it; ``.`` names the cwd on purpose.
    """
    if value == "":
        raise CliError(
            f"{arg} is an empty path; pass '.' to mean the current directory",
            code=EXIT_USAGE,
        )


def refuse_salvage_without_seek(archive: str) -> None:
    """Fail fast when ``--salvage`` meets an archive the CLI would read forward only:
    ``-`` (stdin) or a path that can be read only once (:func:`is_read_once`), such as
    a pipe. Salvage needs a file that can seek. A URL can: it is read with range
    requests."""
    if archive == "-" or (archive and not is_remote(archive) and is_read_once(archive)):
        raise CliError(
            "--salvage needs a file that can seek; save the input to a file first, "
            "then pass that file",
            code=EXIT_USAGE,
        )


@contextmanager
def open_for_cli(
    archive: str | Path,
    *,
    password: PasswordInput = None,
    track_io: bool = False,
    config: ArchiveyConfig | None = None,
    stdin: BinaryIO | None = None,
    err: TextIO | None = None,
    format: ArchiveFormat | None = None,
    progress: ProgressCallback | None = None,
    on_diagnostic: OnDiagnostic | None = None,
    reopens: bool = False,
) -> Generator[ForwardArchiveReader, None, None]:
    """Open an archive, optionally wrapping the call in measurement for ``--track-io``.

    A path that can be read only once (see :func:`is_read_once`) opens in pipe mode
    (``open_pipe()``): the user cannot choose the mode, so the CLI chooses the one that
    can work. Each verb then reads the archive in one forward pass. ``-`` reads
    ``stdin``, which opens in pipe mode as well when it cannot seek. ``format`` skips
    detection, as ``open_archive(format=)`` does. ``progress`` shows how far the
    archive's file is read (``open_archive(on_source_read=)``); it is closed when the
    block ends. ``on_diagnostic`` is ``open_archive(on_diagnostic=)``.
    ``reopens`` opens a ``stdin`` that can seek for random access, as a path is, for a
    verb that opens members outside its pass.
    """
    require_archive(str(archive), stdin)
    source: Any
    if archive == "-" and stdin is not None:
        # A redirect from a file (``archivey cat - < backup.7z``) can seek, and opens
        # as the file it is, in streaming mode unless the verb reopens members; only a
        # real pipe opens in pipe mode.
        source, pipe = stdin, not stdin_can_seek(stdin)
        streaming = pipe or not reopens
    else:
        # A URL resolves to an fsspec OpenFile, which is never read-once: the library
        # reads it with range requests.
        source = resolve_archive(str(archive))
        pipe = not is_remote(str(archive)) and is_read_once(archive)
        streaming = pipe
    err = err if err is not None else sys.stderr
    try:
        if track_io:
            with (
                enable_measurement(),
                _open(
                    source,
                    password=password,
                    pipe=pipe,
                    streaming=streaming,
                    config=config,
                    on_source_read=source_read(progress),
                    format=format,
                    on_diagnostic=on_diagnostic,
                ) as reader,
            ):
                yield reader
                if progress is not None:
                    progress.close()
                _report_track_io(reader, err)
        else:
            with _open(
                source,
                password=password,
                pipe=pipe,
                streaming=streaming,
                config=config,
                on_source_read=source_read(progress),
                format=format,
                on_diagnostic=on_diagnostic,
            ) as reader:
                yield reader
    finally:
        # Cleared before any later line: the error of a failed open, the summary.
        if progress is not None:
            progress.close()


def source_read(progress: ProgressCallback | None) -> OnSourceRead | None:
    """The ``on_source_read=`` that draws ``progress``, or ``None`` when there is no
    progress line to show."""
    return None if progress is None else progress.source_read


def _open(
    archive: Any,
    *,
    password: PasswordInput,
    pipe: bool,
    streaming: bool,
    config: ArchiveyConfig | None,
    on_source_read: OnSourceRead | None,
    format: ArchiveFormat | None,
    on_diagnostic: OnDiagnostic | None = None,
) -> ForwardArchiveReader:
    try:
        if pipe:
            return refuse_incomplete_members(
                open_pipe(
                    archive,
                    format=format,
                    password=password,
                    config=config,
                    on_source_read=on_source_read,
                    on_diagnostic=on_diagnostic,
                )
            )
        return open_archive(
            archive,
            format=format,
            password=password,
            streaming=streaming,
            config=config,
            on_source_read=on_source_read,
            on_diagnostic=on_diagnostic,
        )
    except StreamNotSeekableError as exc:
        shown = archive if isinstance(archive, (str, Path)) else "stdin"
        message = read_once_refusal(shown, exc, pipe=pipe)
        if message is None:
            raise
        raise CliError(message) from exc


def refuse_incomplete_members(reader: ForwardArchiveReader) -> ForwardArchiveReader:
    """``reader`` over a pipe, or ``StreamNotSeekableError`` for a ZIP.

    A ZIP says only at its end which members are links or folders, so ``member.type``
    raises until then, and every verb needs it to choose or to print a member.
    """
    found = reader.format
    if found.container is ContainerFormat.ZIP:
        reader.close()
        raise StreamNotSeekableError(
            "a ZIP says what its members are only at its end", source_format=found
        )
    return reader


def stdin_can_seek(stdin: BinaryIO) -> bool:
    """Whether ``stdin`` is a file that can seek, such as a redirect from a file.

    Asks the descriptor's file type first, by the rule :func:`is_read_once` applies to a
    path, because a Windows pipe answers ``seekable()`` with ``True``.
    """
    try:
        mode = os.fstat(stdin.fileno()).st_mode
    except (OSError, AttributeError, ValueError, io.UnsupportedOperation):
        pass
    else:
        if stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISSOCK(mode):
            return False
    try:
        return bool(stdin.seekable())
    except (OSError, AttributeError, ValueError):
        return False


def is_read_once(archive: str | Path) -> bool:
    """Whether ``archive`` is a FIFO, a character device or a socket.

    These are the paths that ``ArchiveSource.for_path`` treats as non-seekable: a
    second open reads different bytes, or waits for a writer that never comes. They
    include ``/dev/stdin`` and ``/proc/self/fd/N`` when that descriptor is a pipe. A
    block device rereads fine. A path that cannot be stat'ed is not read-once; the open
    reports its error.
    """
    try:
        mode = os.stat(archive).st_mode
    except OSError:
        return False
    return stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISSOCK(mode)


def read_once_refusal(
    archive: str | Path, exc: BaseException, *, pipe: bool
) -> str | None:
    """The CLI message for a read-once path whose format needs to seek, or ``None``.

    ``None`` unless the open was in pipe mode and raised
    ``StreamNotSeekableError``: any other failure keeps its own message. The library's
    message suggests a file or a ``BytesIO``, which a CLI user cannot pass;
    this one names what the user can do. The one place that makes this decision:
    ``open_for_cli`` raises the message as a ``CliError``, and ``info`` prints it as its
    ``open:`` field.

    The path is ``/``-separated here, because the caller escapes the whole message and
    an escaped native Windows path would have every separator doubled.
    """
    if not pipe or not isinstance(exc, StreamNotSeekableError):
        return None
    fmt = exc.source_format
    subject = (
        f"the {format_format_label(fmt)} format"
        if fmt is not None
        else "this archive's format"
    )
    return (
        f"{display_path(archive)}: {subject} cannot be read from a pipe or device. "
        f"It needs to seek, and a pipe or device can be read only once. Copy the "
        f"archive to a regular file first, then run archivey on that file."
    )


def _report_track_io(reader: ForwardArchiveReader, err: TextIO) -> None:
    stats = io_stats(reader)
    if stats is None:
        print("track-io: counters unavailable for this reader", file=err)
        return
    consumed_s = (
        "-"
        if stats.compressed_bytes_consumed is None
        else str(stats.compressed_bytes_consumed)
    )
    remote = ""
    if stats.remote_requests is not None:
        # A URL source: a seek is free there, a request is what costs.
        fetched = stats.remote_bytes_fetched or 0
        size = stats.remote_size or 0
        share = f"{100 * fetched / size:.2f}%" if size else "-"
        remote = (
            f" remote_requests={stats.remote_requests}"
            f" remote_bytes_fetched={fetched}"
            f" remote_size={size}"
            f" remote_fetched_share={share}"
        )
    print(
        "track-io:"
        f" bytes_decompressed={stats.bytes_decompressed}"
        f" compressed_bytes_consumed={consumed_s}"
        f" source_seek_count={stats.source_seek_count}"
        f"{remote}",
        file=err,
    )


def write_whole(sink: BinaryIO, data: bytes) -> None:
    """Write all of ``data``, or raise ``OSError``.

    Under ``PYTHONUNBUFFERED=1`` or ``python -u``, stdout's ``buffer`` is a raw file,
    whose ``write`` can take part of the data (a disk that fills up, a signal while a
    pipe is full) and returns how much, or ``None`` for a non-blocking pipe that is
    full.
    """
    rest: bytes | memoryview = data
    while rest:
        written = sink.write(rest)
        if not written:
            raise BlockingIOError(
                errno.EAGAIN, "standard output took no more data", len(data) - len(rest)
            )
        rest = memoryview(rest)[written:]
