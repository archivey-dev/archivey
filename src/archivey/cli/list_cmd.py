"""``list`` / ``l`` verb."""

from __future__ import annotations

import sys
from typing import TextIO

from archivey.cli.common import open_for_cli
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK
from archivey.cli.filters import MemberSelection
from archivey.cli.format import (
    SalvageFind,
    format_error_detail,
    format_long_listing,
    format_member_details,
    format_member_line,
)
from archivey.cli.json_output import member_record, write_json_line
from archivey.cli.password import resolve_password
from archivey.cli.progress import make_progress_callback
from archivey.config import ArchiveyConfig, PasswordInput
from archivey.diagnostics import Diagnostic, DiagnosticCode, SalvageScanContext

# The codes salvage marks a member it found with; the context names the member.
_FOUND_CODES = frozenset(
    {
        DiagnosticCode.MEMBER_FOUND_BY_SCAN,
        DiagnosticCode.MEMBER_NAME_UNKNOWN,
        DiagnosticCode.MEMBER_HIDDEN,
    }
)


def run_list(
    *,
    archive: str,
    patterns: list[str],
    exclude: list[str],
    exact: bool = False,
    digests: bool,
    long: bool,
    details: bool,
    json_lines: bool = False,
    verbose: bool,
    password: str | None,
    track_io: bool,
    hide_progress: bool = False,
    config: ArchiveyConfig | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    pwd: PasswordInput = resolve_password(password)
    selection = MemberSelection(patterns, exclude, exact=exact)
    # A status line while the listing reads the file (a .tar.gz is read to its end,
    # a URL request by request), cleared before the first line is printed.
    progress = make_progress_callback(hide_progress=hide_progress, stream=err)
    if progress is not None:
        # Every stderr line, log lines included, clears the status line first.
        err = progress.guard(err)
    # The members salvage found (--salvage), by member id, with how it found each.
    # Taken from the callback, which sees every record: the reader keeps only a
    # capped number.
    found: dict[int, SalvageFind] = {}

    def note_found(diagnostic: Diagnostic) -> None:
        context = diagnostic.context
        if (
            diagnostic.code in _FOUND_CODES
            and isinstance(context, SalvageScanContext)
            and context.member_id is not None
        ):
            found.setdefault(
                context.member_id,
                SalvageFind(
                    context.method,
                    name_unknown=diagnostic.code is DiagnosticCode.MEMBER_NAME_UNKNOWN,
                ),
            )

    with open_for_cli(
        archive,
        password=pwd,
        track_io=track_io,
        config=config,
        err=err,
        progress=progress,
        on_diagnostic=note_found,
    ) as reader:
        try:
            report = reader.members_report()
        finally:
            if progress is not None:
                progress.close()
        # Select before printing, so the pattern warnings come first. ``list`` exits 0
        # when the patterns select nothing: the listing itself succeeded. A listing
        # that ends in damage gives no pattern warning; its error is printed below.
        selected = selection.settle_from(report, err=err)
        if long:
            for line in format_long_listing(
                selected, digests=digests, verbose=verbose, found=found
            ):
                print(line, file=out)
        for index, member in enumerate(() if long else selected):
            if json_lines:
                write_json_line(member_record(member, found=found), out)
            elif details:
                if index:
                    print(file=out)
                for line in format_member_details(member, found=found):
                    print(line, file=out)
            else:
                print(
                    format_member_line(
                        member, digests=digests, verbose=verbose, found=found
                    ),
                    file=out,
                )
        if report.error is not None:
            print(f"archivey: {format_error_detail(report.error)}", file=err)
            return EXIT_FAIL
    return EXIT_OK
