"""``info`` / ``i`` / ``detect`` verb — format detection + archive identity."""

from __future__ import annotations

import os
import sys
from typing import Any, BinaryIO, TextIO

from archivey import ForwardArchiveReader, detect_format, open_archive, open_pipe
from archivey.cli.common import (
    is_read_once,
    read_once_refusal,
    refuse_incomplete_members,
    require_archive,
    source_read,
    stdin_can_seek,
)
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK
from archivey.cli.format import (
    escape_path,
    format_access_summary,
    format_error_detail,
    format_field_value,
    format_format_label,
    probe_content_hint,
)
from archivey.cli.json_output import archive_record, write_json_line
from archivey.cli.password import CliPassword, resolve_password
from archivey.cli.progress import make_progress_callback
from archivey.cli.sources import is_remote, resolve_archive, url_label
from archivey.config import ArchiveyConfig, PasswordInput
from archivey.cost import CostReceipt
from archivey.detection import FormatInfo
from archivey.exceptions import ArchiveyError
from archivey.terminal import escape_control_chars


def _field(key: str, text: str, out: TextIO) -> None:
    """Print one ``key: value`` line; ``text`` must already be terminal-safe."""
    print(f"{key + ':':<12} {text}", file=out)


def _line(key: str, value: object, out: TextIO) -> None:
    """Print one ``key: value`` line, escaping the value.

    Every value is escaped, not only the ones known to come from the archive today.
    The comment is the obvious one — arbitrary bytes, up to 64 KiB in a ZIP — but the
    version string and the ``extra`` bag are archive- or backend-derived too, and an
    escape costs nothing on the enums, booleans and integers that make up the rest.
    The value goes through :func:`~archivey.cli.format.format_field_value`, which
    ``list --details`` uses too, so ``bytes`` print as ``hex:<digits>`` in both.
    The key is escaped as well: ``extra.<key>`` names come from the open ``extra`` bag.

    Two values do not go through here. The archive path goes through
    :func:`~archivey.cli.format.escape_path`, which renders it ``/``-separated
    first so a Windows path's separators are not doubled; and an exception goes
    through :func:`~archivey.cli.format.format_error_detail`, because archivey's own
    exceptions have already escaped their message.
    """
    _field(escape_control_chars(key), format_field_value(value), out)


def _print_cost_axes(cost: CostReceipt, out: TextIO) -> None:
    """Verbose breakdown of the three CostReceipt axes (plus solid_block_count)."""
    _line("listing", cost.listing_cost.value, out)
    _line("access_cost", cost.access_cost.value, out)
    _line("stream", cost.stream_capability.value, out)
    blocks = cost.solid_block_count
    _line("solid_blocks", blocks if blocks is not None else "-", out)
    for note in cost.notes:
        _line("cost_note", note, out)


def _print_identity(archive: str, detected: FormatInfo, out: TextIO) -> None:
    if is_remote(archive):
        # A URL is not a local path: no separator normalization, and no credentials
        # or signed query.
        _field("path", escape_control_chars(url_label(archive)), out)
    else:
        _field("path", escape_path(archive), out)
    _line("format", format_format_label(detected.format), out)
    _line("confidence", detected.confidence.value, out)
    _line("detected_by", detected.detected_by, out)
    if detected.payload_offset:
        # Printed under its older name, which output parsers may match on: any
        # prefix, not only a self-extractor's stub (FormatInfo.payload_offset).
        _line("sfx_offset", detected.payload_offset, out)
    if detected.prefixed:
        # Separate from ``sfx_offset``: a ZIP whose offsets count from the start of
        # the file is prefixed at offset 0 (FormatInfo.prefixed).
        _line("prefixed", True, out)
    if detected.payload_end is not None:
        _line("payload_end", detected.payload_end, out)


def _can_reread(path: str) -> bool:
    """Whether opening ``path`` again reads the same bytes.

    False for a FIFO, a character device or a socket, the same set that
    ``ArchiveSource.for_path`` treats as non-seekable; a block device rereads fine.
    Also false for a path that cannot be stat'ed, which the existence check is for:
    ``is_read_once`` reports ``False`` for such a path, so without the check it would
    count as rereadable and detection would run on a path the open already failed on.
    """
    return os.path.exists(path) and not is_read_once(path)


def run_info(
    *,
    archive: str,
    password: CliPassword,
    track_io: bool,
    verbose: bool,
    hide_progress: bool = False,
    json_line: bool = False,
    config: ArchiveyConfig | None = None,
    stdin: BinaryIO | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    require_archive(archive, stdin)
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    if track_io:
        print("track-io: n/a for info (no member-body decode)", file=err)

    pwd: PasswordInput = resolve_password(password)
    identity_printed = False
    # A read-once path opens in pipe mode, as in the other verbs: nothing below
    # needs random access, and only pipe mode reads a pipe.
    source: Any
    from_stdin = archive == "-" and stdin is not None
    if from_stdin:
        source, remote, pipe = stdin, False, not stdin_can_seek(stdin)
    else:
        source = resolve_archive(archive)
        remote = is_remote(archive)
        pipe = not remote and is_read_once(archive)
    # A status line while the open reads the file, cleared before the first line.
    progress = make_progress_callback(hide_progress=hide_progress, stream=err)
    if progress is not None:
        # Every stderr line, log lines included, clears the status line first.
        err = progress.guard(err)
    try:
        try:
            opened: ForwardArchiveReader
            if pipe:
                opened = refuse_incomplete_members(
                    open_pipe(
                        source,
                        password=pwd,
                        config=config,
                        on_source_read=source_read(progress),
                    )
                )
            else:
                opened = open_archive(
                    source,
                    password=pwd,
                    config=config,
                    on_source_read=source_read(progress),
                )
        except BaseException:
            # Cleared before the error is printed.
            if progress is not None:
                progress.close()
            raise
        with opened as reader:
            # Cleared before the first line. Inside the ``with``: a close that raises
            # (stderr gone) still closes the reader.
            if progress is not None:
                progress.close()
            # The open already detected the format; print what it found rather than
            # detecting a second time. No format= is passed, so it is never None.
            detected = reader.format_info
            assert detected is not None
            if json_line:
                refused: ArchiveyError | None = None
                info = None
                try:
                    info = reader.info
                except ArchiveyError as exc:
                    refused = exc
                # Printed after a refusal too, with what detection found, as the plain
                # output does. The handler below can't detect again on a pipe.
                identity_printed = True
                write_json_line(
                    archive_record(
                        archive, detected, info, reader.diagnostics.retained
                    ),
                    out,
                )
                if refused is not None:
                    raise refused
                return EXIT_OK
            _print_identity(archive, detected, out)
            identity_printed = True
            info = reader.info
            _line("version", info.format_version or "-", out)
            _line("solid", info.is_solid, out)
            _line("access", format_access_summary(info.cost), out)
            if verbose:
                _print_cost_axes(info.cost, out)
            _line("enc_headers", info.is_encrypted, out)
            _line("multivolume", info.is_multivolume, out)
            _line(
                "members",
                info.member_count if info.member_count is not None else "-",
                out,
            )
            if info.comment:
                _line("comment", info.comment, out)
            if verbose and info.extra:
                for key, value in sorted(info.extra.items()):
                    _line(f"extra.{key}", value, out)
    except ArchiveyError as exc:
        # When the open itself failed, identity comes from detection alone: printed
        # when the format was recognised (the open error is still a failure), and when
        # it was not, detection's own error is the one to report. Detection opens the
        # path again, so it is skipped for a pipe, a character device or a socket: those
        # are read once, so a second open gets different bytes or waits for a writer
        # that never comes.
        # A URL is read with range requests, so it always rereads; local existence
        # says nothing about it.
        # Standard input is not detected again either: the failed open moved it.
        rereads = not from_stdin and (remote or _can_reread(archive))
        if not identity_printed and rereads:
            detected = detect_format(source, config=config)
            if json_line:
                # What detection can still say; the error itself goes to stderr.
                write_json_line(
                    archive_record(
                        archive, detected, None, detected.diagnostics.retained
                    ),
                    out,
                )
            else:
                _print_identity(archive, detected, out)
        elif json_line and not identity_printed and exc.source_format:
            # Detection can't run again: the error has the format.
            write_json_line(archive_record(archive, exc.source_format, None, None), out)
        refusal = read_once_refusal("stdin" if from_stdin else archive, exc, pipe=pipe)
        if refusal is not None:
            _field("open", escape_control_chars(refusal), err)
        else:
            _field("open", format_error_detail(exc), err)
            hint = probe_content_hint(exc)
            if hint is not None:
                print(hint, file=err)
        return EXIT_FAIL
    return EXIT_OK
