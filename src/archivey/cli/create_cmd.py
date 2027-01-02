"""``create`` and ``convert`` verbs: write a new archive."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import os
import re
import shutil
import sys
from collections.abc import Callable, Generator
from decimal import Decimal
from typing import TYPE_CHECKING, Any, BinaryIO, NamedTuple, TextIO

from archivey.cli.common import open_for_cli, reject_empty_path
from archivey.cli.errors import CliError
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.filters import MemberSelection, compile_patterns
from archivey.cli.format import format_error_detail
from archivey.cli.password import CliPassword, resolve_password
from archivey.cli.progress import make_progress_callback
from archivey.config import ArchiveyConfig
from archivey.diagnostics import Diagnostic, DiagnosticCode
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
)
from archivey.terminal import quoted
from archivey.types import ArchiveMember

if TYPE_CHECKING:
    from archivey.writing import ArchiveWriter

# A single compressed file rather than an archive, unless the name says ``.tar`` too.
_STREAM_ENDINGS = ("gz", "bz2", "xz", "zst")
_ARCHIVE_ENDINGS = ("tar", "tar.gz", "tar.bz2", "tar.xz", "tar.zst", "zip", "7z")


class OutputOptions(NamedTuple):
    """What ``create`` and ``convert`` share on the command line."""

    format: str | None
    compression: str | None
    level: str | None
    overwrite: str
    reproducible: bool
    stop_on_error: bool


class MaxSize(NamedTuple):
    """``--max-size``: a number of bytes, or ``None`` for no limit."""

    bytes: int | None


def parse_max_size(text: str) -> MaxSize:
    """``500M``, ``10G``, ``1.5TiB``, a plain number of bytes, or ``none``. Units are
    powers of 1024."""
    if text.lower() == "none":
        return MaxSize(None)
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KMGT]?)(?:I?B)?", text.upper())
    if match is None:
        raise argparse.ArgumentTypeError(
            f"{quoted(text)} is not a size. Give one such as 500M or 10G, or none"
        )
    unit = 1024 ** " KMGT".index(match[2] or " ")
    return MaxSize(int(Decimal(match[1]) * unit))


def archive_name(path: str) -> str:
    """The name a path typed on the command line gets in the archive: the path itself,
    as ``tar`` and ``zip`` store it.

    What would lead out of the folder it is unpacked in is removed: a drive, a leading
    ``/``, and everything up to the last ``..``. ``.`` becomes no name at all, so its
    contents go at the top of the archive.
    """
    rest = os.path.splitdrive(path)[1]
    if os.sep != "/":
        rest = rest.replace(os.sep, "/")
    parts = [p for p in rest.split("/") if p not in ("", ".")]
    while ".." in parts:
        parts = parts[parts.index("..") + 1 :]
    return "/".join(parts)


def _level(value: str | None) -> Any:
    if value is None:
        return "default"
    try:
        return int(value)
    except ValueError:
        return value


def _in_cli_terms(message: str) -> str:
    """The library's words for a caller in Python, as the command line says them."""
    message = re.sub(r"^[a-z_]+\(\) ", "the command ", message)
    return re.sub(
        r"""(?<![A-Za-z0-9_])(format|compression|level|overwrite)=["']?([^ ,"']+)?["']?""",
        lambda m: f"--{m[1]} {m[2]}" if m[2] else f"--{m[1]}",
        message,
    )


@contextlib.contextmanager
def _usage_errors() -> Generator[None]:
    """The library's refusals of an argument, as usage errors of the command."""
    try:
        yield
    except ArchiveyUsageError as exc:
        raise CliError(_in_cli_terms(exc.raw_message), code=EXIT_USAGE) from exc
    except FileExistsError as exc:
        raise CliError(_in_cli_terms(str(exc)), code=EXIT_FAIL) from exc


def _check_format(options: OutputOptions, *, streams: bool) -> None:
    """Refuse a ``--format`` that cannot be written, before anything is opened. The
    library would list every format that archivey reads."""
    known = _ARCHIVE_ENDINGS + _STREAM_ENDINGS
    if options.format is None or options.format.lower() in known:
        return
    names = _ARCHIVE_ENDINGS + (_STREAM_ENDINGS if streams else ())
    raise CliError(
        f"--format {quoted(options.format)} is not a format archivey can write. "
        f"It can write {', '.join(names)}.",
        code=EXIT_USAGE,
    )


def _destination(output: str, options: OutputOptions, sink: BinaryIO | None) -> Any:
    reject_empty_path(output, arg="the output")
    if output != "-":
        return output
    if options.format is None:
        raise CliError("- (standard output) needs --format", code=EXIT_USAGE)
    if sink is None:
        raise CliError("no binary standard output to write to", code=EXIT_USAGE)
    if sink.isatty():
        raise CliError("not writing an archive to a terminal", code=EXIT_USAGE)
    return sink


def _is_undone(output: str) -> bool:
    """Whether nothing is left at ``output`` when the write fails, as at a path. What
    went to standard output, a named pipe or a device stays there."""
    return output != "-" and (os.path.isfile(output) or not os.path.exists(output))


def _write(
    output: str,
    options: OutputOptions,
    sink: BinaryIO | None,
    config: ArchiveyConfig | None,
    fill: Callable[[ArchiveWriter], None],
) -> int:
    """Write one archive. Members left out for an error, or cut because the file grew,
    make the exit code 1; the library's log lines have named them."""
    # Imported here, so that no other verb pays for it.
    from archivey.writing import create_archive

    failed = 0

    def count(diagnostic: Diagnostic) -> None:
        nonlocal failed
        # As in GNU tar, a file that grew makes the exit code 1 too.
        failed += diagnostic.code is DiagnosticCode.MEMBER_SOURCE_GREW or (
            diagnostic.code is DiagnosticCode.MEMBER_NOT_WRITTEN
            and bool(diagnostic.context.to_dict()["failed"])
        )

    dest = _destination(output, options, sink)
    with _usage_errors():
        archive = create_archive(
            dest,
            options.format,
            compression=options.compression,
            level=_level(options.level),
            overwrite="replace" if options.overwrite == "replace" else "error",
            reproducible=options.reproducible,
            config=config,
            on_diagnostic=count,
        )
        with archive:
            fill(archive)
    return EXIT_FAIL if failed else EXIT_OK


def _is_single_stream(output: str, options: OutputOptions) -> bool:
    if options.format is not None:
        return options.format.lower() in _STREAM_ENDINGS
    stem, dot, ending = os.path.basename(output).lower().rpartition(".")
    return bool(dot) and ending in _STREAM_ENDINGS and not stem.endswith(".tar")


def run_create(
    *,
    archive: str,
    paths: list[str],
    exclude: list[str],
    options: OutputOptions,
    sink: BinaryIO | None,
    owners: bool = True,
    config: ArchiveyConfig | None = None,
    err: TextIO | None = None,
) -> int:
    """Pack ``paths`` into a new archive, each under the path that was typed."""
    if not paths:
        raise CliError("nothing to pack: give a file or a folder", code=EXIT_USAGE)
    for path in paths:
        reject_empty_path(path, arg="a path to pack")
    _check_format(options, streams=True)
    if _is_single_stream(archive, options):
        return _compress(archive, paths, exclude, options, sink)
    err = err if err is not None else sys.stderr
    excludes = [(text, compile_patterns([text], exclude=True)[0]) for text in exclude]
    matched: set[str] = set()

    def keep(member: ArchiveMember) -> ArchiveMember | None:
        hits = [text for text, matches in excludes if matches(member)]
        matched.update(hits)
        return None if hits else member

    def fill(writer: ArchiveWriter) -> None:
        for path in paths:
            writer.add_path(
                path,
                name=archive_name(path),
                filter=keep,
                owners=owners,
                on_problem="stop" if options.stop_on_error else "continue",
            )
        for text in dict.fromkeys(exclude):
            if text not in matched:
                print(f"warning: --exclude matched nothing: {text!r}", file=err)

    return _write(archive, options, sink, config, fill)


def _compress(
    output: str,
    paths: list[str],
    exclude: list[str],
    options: OutputOptions,
    sink: BinaryIO | None,
) -> int:
    from archivey.writing import create_stream

    if len(paths) != 1 or exclude or os.path.isdir(paths[0]):
        raise CliError(
            f"{quoted(output)} is a compressed file, which holds one file. Give one, "
            f"or name a .tar inside it, such as .tar.gz",
            code=EXIT_USAGE,
        )
    if options.compression is not None:
        raise CliError(
            "--compression is for the members of a ZIP or a 7z", code=EXIT_USAGE
        )
    dest = _destination(output, options, sink)
    with open(paths[0], "rb") as source, _usage_errors():
        if (
            output != "-"
            and os.path.exists(output)
            and os.path.samefile(paths[0], output)
        ):
            raise CliError("the output is the file to compress", code=EXIT_USAGE)
        with create_stream(
            dest,
            options.format,
            level=_level(options.level),
            overwrite="replace" if options.overwrite == "replace" else "error",
        ) as out:
            shutil.copyfileobj(source, out, 1 << 20)
    return EXIT_OK


def run_convert(
    *,
    archive: str,
    output: str,
    patterns: list[str],
    exclude: list[str],
    options: OutputOptions,
    sink: BinaryIO | None,
    password: CliPassword,
    exact: bool = False,
    max_size: MaxSize | None = None,
    stdin: BinaryIO | None = None,
    track_io: bool = False,
    hide_progress: bool = False,
    config: ArchiveyConfig | None = None,
    err: TextIO | None = None,
) -> int:
    """Write the members of ``archive`` into a new archive of another format."""
    _check_format(options, streams=False)
    if _is_single_stream(output, options):
        raise CliError(
            "the output would be a compressed file, which holds one file and no "
            "names. Name a .tar inside it, such as .tar.gz",
            code=EXIT_USAGE,
        )
    # Before the patterns are judged, whose answer depends on the archive.
    _destination(output, options, sink)
    err = err if err is not None else sys.stderr
    selection = MemberSelection(patterns, exclude, exact=exact)
    limits = None
    if max_size is not None:
        limits = dataclasses.replace(
            (config or ArchiveyConfig()).extraction_limits,
            max_extracted_bytes=max_size.bytes,
        )
    progress = make_progress_callback(hide_progress=hide_progress, stream=err)
    if progress is not None:
        err = progress.guard(err)
    with open_for_cli(
        archive,
        stdin=stdin,
        password=resolve_password(password),
        track_io=track_io,
        config=config,
        err=err,
        progress=progress,
    ) as reader:
        nothing_selected = "no member matches the patterns"
        indexed = None
        if selection.predicate is not None:
            indexed = reader.members_report_if_available()
        if indexed is not None:
            # Judged before the output is begun: standard output can't be taken back.
            selection.settle_from(indexed, err=err)
            if selection.settled and selection.selects_nothing:
                raise CliError(nothing_selected, code=EXIT_FAIL)

        def fill(writer: ArchiveWriter) -> None:
            try:
                writer.add_members(
                    reader,
                    selection.predicate,
                    limits=limits,
                    on_problem="stop" if options.stop_on_error else "continue",
                )
            except ResourceLimitError as exc:
                # The library names its own argument.
                text, found, _ = exc.raw_message.rpartition(
                    " (ExtractionLimits.max_extracted_bytes)"
                )
                if not found:
                    raise
                raise CliError(
                    f"{text}. Pass --max-size to allow more.", code=EXIT_FAIL
                ) from exc
            except CorruptionError as exc:
                if (
                    options.stop_on_error
                    or exc.member_name is None
                    # The damage is in what all members share, so --exclude would only
                    # meet it later.
                    or isinstance(exc, TruncatedError)
                    or reader.info.is_solid
                ):
                    raise
                # Smaller members are left out. This one was already half written.
                result = (
                    "No archive was written"
                    if _is_undone(output)
                    else "Throw away what was written, which is only part of an archive"
                )
                raise CliError(
                    f"{format_error_detail(exc)}. "
                    f"The damage showed only after part of that member was written, so "
                    f"it could not be left out. {result}. Pass --exclude to leave the "
                    f"member out.",
                    code=EXIT_FAIL,
                ) from exc
            if not selection.settled and selection.report(err=err):
                # Raised in the block, so no archive with nothing in it is left.
                raise CliError(nothing_selected, code=EXIT_FAIL)
            listing = reader.members_report_if_available()
            members = () if listing is None else listing
            if reader.info.is_encrypted or any(m.is_encrypted for m in members):
                print("note: the source is encrypted. The new archive is not", file=err)

        return _write(output, options, sink, config, fill)
