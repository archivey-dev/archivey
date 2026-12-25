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
from archivey.cli.filters import MemberSelection
from archivey.cli.format import escape_member_name
from archivey.cli.password import resolve_password
from archivey.cli.progress import make_progress_callback
from archivey.config import ArchiveyConfig
from archivey.diagnostics import (
    Diagnostic,
    MemberNotWrittenContext,
    MemberSourceGrewContext,
)
from archivey.exceptions import ArchiveyUsageError, ResourceLimitError
from archivey.terminal import quoted
from archivey.types import ArchiveMember

if TYPE_CHECKING:
    from archivey.writing import ArchiveWriter

# A single compressed file rather than an archive, unless the name says ``.tar`` too.
_STREAM_ENDINGS = ("gz", "bz2", "xz", "zst")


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
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KMGT]?)(?:i?B)?", text, re.IGNORECASE)
    if match is None:
        raise argparse.ArgumentTypeError(
            f"{quoted(text)} is not a size. Give one such as 500M or 10G, or none"
        )
    unit = 1024 ** " KMGT".index(match[2].upper() or " ")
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


@contextlib.contextmanager
def _usage_errors() -> Generator[None]:
    """The library's refusals of an argument, as usage errors of the command."""
    try:
        yield
    except ArchiveyUsageError as exc:
        raise CliError(exc.raw_message, code=EXIT_USAGE) from exc
    except FileExistsError as exc:
        # The library's advice is an argument of its own.
        text = str(exc).split(" Pass overwrite=")[0]
        raise CliError(
            f"{text} Pass --overwrite replace to replace it.", code=EXIT_FAIL
        ) from exc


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
        context = diagnostic.context
        # As in GNU tar, a file that grew makes the exit code 1 too.
        failed += isinstance(context, MemberSourceGrewContext) or (
            isinstance(context, MemberNotWrittenContext) and context.failed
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
    config: ArchiveyConfig | None = None,
) -> int:
    """Pack ``paths`` into a new archive, each under the path that was typed."""
    if not paths:
        raise CliError("nothing to pack: give a file or a folder", code=EXIT_USAGE)
    for path in paths:
        reject_empty_path(path, arg="a path to pack")
    if _is_single_stream(archive, options):
        return _compress(archive, paths, exclude, options, sink)
    selection = MemberSelection([], exclude).predicate

    def keep(member: ArchiveMember) -> ArchiveMember | None:
        return member if selection is None or selection(member) else None

    def fill(writer: ArchiveWriter) -> None:
        for path in paths:
            writer.add_path(
                path,
                name=archive_name(path),
                filter=keep,
                on_problem="stop" if options.stop_on_error else "continue",
            )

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
        raise CliError("--compression is for a ZIP's members", code=EXIT_USAGE)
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
    password: str | None,
    max_size: MaxSize | None = None,
    track_io: bool = False,
    hide_progress: bool = False,
    config: ArchiveyConfig | None = None,
    err: TextIO | None = None,
) -> int:
    """Write the members of ``archive`` into a new archive of another format."""
    err = err if err is not None else sys.stderr
    selection = MemberSelection(patterns, exclude)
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
        password=resolve_password(password),
        track_io=track_io,
        config=config,
        err=err,
        progress=progress,
    ) as reader:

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
            if selection.selects_nothing:
                # Raised in the block, so no archive with nothing in it is left.
                raise CliError("no member matches the patterns", code=EXIT_FAIL)

        code = _write(output, options, sink, config, fill)
    for pattern in selection.unmatched_includes():
        print(
            f"WARNING: pattern matched no member: {escape_member_name(pattern)}",
            file=err,
        )
    return code
