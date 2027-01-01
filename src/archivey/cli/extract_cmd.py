"""``extract`` / ``x`` verb: write an archive's members to disk and report the outcome.

``main`` calls :func:`run_extract` with the parsed options. A run takes four steps:

1. Choose the destination. ``-d`` names it; otherwise :mod:`archivey.cli.smart_dest`
   picks the current directory or a new wrapper folder named after the archive.
2. Extract with the reader's ``extract_all``, which applies the safety and overwrite
   policies and returns an :class:`~archivey.ExtractionReport`.
3. When step 1 chose a new wrapper it may hoist out of (the archive has no cheap
   index, or its single root's name is taken in the current directory),
   :mod:`archivey.cli.hoist` moves a single top-level entry up out of it. Under
   ``--dry-run`` it says what that move would do instead.
4. :mod:`archivey.cli.extract_report` prints the outcome of each member that needs a
   line, then the summary, and :func:`_exit_for_outcomes` turns the counts into the
   exit code.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import BinaryIO, TextIO

from archivey import ExtractionPolicy
from archivey.cli.choices import from_cli_choice
from archivey.cli.common import (
    open_for_cli,
    outer_format_for,
    reject_empty_path,
    require_archive,
    salvage_finds,
)
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_POLICY
from archivey.cli.extract_report import ExtractCounts, final_paths, report_extraction
from archivey.cli.filters import MemberSelection
from archivey.cli.format import escape_path, format_error_detail
from archivey.cli.hoist import HoistResult, maybe_hoist_single_root, predict_hoist
from archivey.cli.json_output import (
    diagnostic_records,
    error_record,
    extraction_record,
    json_value,
    write_json_line,
)
from archivey.cli.logging_config import member_skips_reported_elsewhere
from archivey.cli.password import CliPassword, resolve_password
from archivey.cli.progress import ProgressCallback, make_progress_callback
from archivey.cli.smart_dest import SmartDestPlan, UrlName, resolve_smart_dest
from archivey.cli.sources import (
    http_error_type,
    is_remote,
    resolve_archive,
    url_file_name,
)
from archivey.cli.unchecked import DamageNotes, unchecked_members, warn_unchecked
from archivey.config import ArchiveyConfig, PasswordInput
from archivey.diagnostics import Diagnostic
from archivey.exceptions import ArchiveyError, CorruptionError
from archivey.paths import strip_components
from archivey.types import (
    ArchiveMember,
    ExtractionProgress,
    ExtractionStatus,
    OnProblemStr,
    OverwritePolicy,
)


def _missing_dirs(target: Path) -> list[Path]:
    """``target`` and those of its parents that do not exist yet, deepest first."""
    missing: list[Path] = []
    path = target
    while not os.path.lexists(path) and path != path.parent:
        missing.append(path)
        path = path.parent
    return missing


def _remove_empty_dirs(paths: list[Path]) -> None:
    """Remove each directory in ``paths``, deepest first, while it is empty."""
    for path in paths:
        try:
            path.rmdir()
        except OSError:
            return


def _exit_for_outcomes(*, blocked: int, failed: int, hoist_ok: bool) -> int:
    """Map extract outcomes to exit codes: FAILED→1, policy-only BLOCKED→3."""
    if not hoist_ok or failed:
        return EXIT_FAIL
    if blocked:
        return EXIT_POLICY
    return EXIT_OK


class _StripComponents:
    """The ``filter=`` of ``--strip-components``, which notes what had no name left:
    whether anything, and the ids of the members that are not folders."""

    def __init__(self, n: int) -> None:
        self._strip = strip_components(n)
        self.skipped_any = False
        self.left_out: set[int] = set()

    def __call__(self, member: ArchiveMember) -> ArchiveMember | None:
        stripped = self._strip(member)
        if stripped is None:
            self.skipped_any = True
            if not member.is_dir:
                self.left_out.add(member.member_id)
        return stripped


def _report_left_out(left_out: set[int], n: int, *, err: TextIO) -> None:
    """Say how many members ``--strip-components`` skipped. The folders it is there to
    drop are not counted."""
    print(
        f"skipped {len(left_out)} member(s) with no name left after "
        f"--strip-components {n}",
        file=err,
    )


def _report_stop(
    exc: BaseException,
    *,
    extracted: int,
    blocked: int,
    dry_run: bool,
    err: TextIO,
) -> None:
    """Print why an extraction stopped before its end, and what it had done by then.

    The first line carries the ``archivey: `` prefix (see
    ``main._parse_and_dispatch``). Under CONTINUE it can repeat the detail of the
    ``WARNING: Skipping …`` line printed just above it, which ``test`` suppresses.
    That is kept on purpose: the warning says a member was skipped, this line says why
    the run ended, and ``extract`` has no failure counter, so nothing is counted
    twice.
    """
    print(f"archivey: {format_error_detail(exc)}", file=err)
    parts: list[str] = []
    if extracted:
        parts.append(f"{extracted} member(s) extracted")
    if blocked:
        parts.append(f"{blocked} blocked")
    if parts:
        print(f"{', '.join(parts)} before the stop", file=err)
    print("extraction stopped; remaining members were not extracted", file=err)
    if dry_run:
        print("dry run: nothing was written", file=err)


def run_extract(
    *,
    archive: str,
    dest: str | None,
    patterns: list[str],
    exclude: list[str],
    exact: bool = False,
    policy: str,
    overwrite: str,
    password: CliPassword,
    track_io: bool,
    config: ArchiveyConfig | None = None,
    hide_progress: bool,
    verbose: bool,
    stop_on_error: bool = False,
    dry_run: bool = False,
    outer: bool = False,
    json_lines: bool = False,
    strip: int = 0,
    stdin: BinaryIO | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run ``archivey extract`` and return its exit code.

    The string options are the command-line spellings (``policy``,
    ``overwrite``); ``dest`` is ``-d``, or ``None`` for the default destination. Every
    line goes to ``err``: the extracted files are the output. ``json_lines`` adds JSON
    on ``out``: an object for each member processed, then one with the summary.
    """
    # On the strings, before Path() turns "" into ".".
    require_archive(archive, stdin)
    if dest is not None:
        reject_empty_path(dest, arg="--dest")
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    pwd: PasswordInput = resolve_password(password)
    selection = MemberSelection(patterns, exclude, exact=exact)
    pred = selection.predicate
    stripped = _StripComponents(strip) if strip else None
    policy_enum = from_cli_choice(ExtractionPolicy, policy)
    overwrite_enum = from_cli_choice(OverwritePolicy, overwrite)
    # Without a flag the command tries every member and reports the rest itself (exit 3
    # for refusals, 1 for failures), so it asks for the report. --salvage also keeps the
    # bytes of a member whose data fails part-way: the damage after it may cut it.
    on_problem: OnProblemStr
    if stop_on_error:
        on_problem = "stop"
    elif config is not None and config.salvage is not None:
        on_problem = "keep_partial"
    else:
        on_problem = "continue"
    # --outer opens the compression layer as a one-file archive: its member is the
    # tar of a .tar.gz, so the extraction writes that file, as gunzip -k would.
    fmt = (
        outer_format_for(
            archive, patterns, exclude, stdin=stdin, config=config, verb="extract"
        )
        if outer
        else None
    )
    base_progress: ProgressCallback | None = make_progress_callback(
        hide_progress=hide_progress, stream=err
    )
    if base_progress is not None:
        # Every stderr line clears the status line and the bar first.
        err = base_progress.guard(err)
    found, note_found = salvage_finds()
    damage = DamageNotes()

    def note(diagnostic: Diagnostic) -> None:
        note_found(diagnostic)
        damage.note(diagnostic)

    with open_for_cli(
        archive,
        password=pwd,
        track_io=track_io,
        config=config,
        stdin=stdin,
        err=err,
        format=fmt,
        # The reads of the archive's file: a status line until the first member, and
        # the bar's position when the members' total size is unknown.
        progress=base_progress,
        on_diagnostic=note,
        reopens=True,
    ) as reader:
        # A complete free index settles the patterns before anything is written.
        # Without one, or with one that ends in damage, the extraction's own pass
        # offers each member to them, and they are judged after it: a separate pass
        # would decompress the archive a second time.
        indexed = reader.members_report_if_available() if pred is not None else None
        if indexed is not None:
            selection.settle_from(indexed, err=err, dest_hint=True)
            if selection.settled and selection.selects_nothing:
                return EXIT_FAIL

        if dest is not None:
            plan = SmartDestPlan(Path(dest), may_hoist=False)
        else:
            # A URL names the folder by its last path segment, never by a redirect or
            # Content-Disposition; a local path by its file name.
            named: Path | UrlName = (
                UrlName(url_file_name(archive, resolve_archive(archive)))
                if is_remote(archive)
                else Path("stdin" if archive == "-" else archive)
            )
            plan = resolve_smart_dest(
                reader, named, pred=pred, name_typed=archive != "-", rename=stripped
            )
            if plan.target != Path("."):
                verb = "would extract" if dry_run else "extracting"
                print(f"{verb} into {escape_path(plan.target)}/", file=err)
        target = plan.target

        # Under STOP, extract_all raises without returning a report — track how
        # many members were extracted / blocked before the stop via progress.
        members_extracted = 0
        members_blocked = 0

        def print_summary(
            *,
            ok: bool,
            dest: Path,
            counts: ExtractCounts | None,
            error: BaseException | None = None,
        ) -> None:
            """The last object of ``--json``. ``counts`` is ``None`` after a stop, which
            leaves no report: only what the progress counted is known."""
            write_json_line(
                {
                    "summary": {
                        "ok": ok,
                        "dest": json_value(dest),
                        "dry_run": dry_run,
                        "extracted": counts.extracted if counts else members_extracted,
                        "renamed": counts.renamed if counts else None,
                        "skipped": counts.skipped if counts else None,
                        "blocked": counts.blocked if counts else members_blocked,
                        "failed": counts.failed if counts else None,
                        "error": None if error is None else error_record(error),
                        "diagnostics": diagnostic_records(reader.diagnostics.retained),
                    }
                },
                out,
            )

        def warn_of_unchecked(*, failed: bool) -> None:
            if config is not None and config.salvage is not None:
                doubtful = unchecked_members(reader, found, damage, failed=failed)
                warn_unchecked(doubtful, err=err)

        # The directories the extraction may create; removed again when it turns
        # out the patterns selected nothing.
        missing_dirs = _missing_dirs(target)

        def on_progress(progress: ExtractionProgress) -> None:
            nonlocal members_extracted, members_blocked
            members_extracted = progress.members_extracted
            members_blocked = progress.members_blocked
            if base_progress is not None:
                base_progress(progress)

        try:
            try:
                with member_skips_reported_elsewhere():
                    report = reader.extract_all(
                        target,
                        members=pred,
                        filter=stripped,
                        policy=policy_enum,
                        overwrite=overwrite_enum,
                        on_progress=on_progress,
                        dry_run=dry_run,
                        on_problem=on_problem,
                    )
            except BrokenPipeError:
                # The progress bar's stream lost its reader. That must reach
                # main(), which exits 141 with no message; the handler below would
                # report it as a failed extraction and exit 1.
                raise
            except (ArchiveyError, OSError, http_error_type()) as exc:
                # A --stop-on-error stop (a failed or refused member) or an
                # always-stop (limits, DiagnosticRaisedError). Exit 1 always on a
                # stop: exit 3 is reserved for a *completed* run with
                # policy blocks and safe members on disk.
                if base_progress is not None:
                    # The pass is over: the bar goes before the report lines.
                    base_progress.close()
                _report_stop(
                    exc,
                    extracted=members_extracted,
                    blocked=members_blocked,
                    dry_run=dry_run,
                    err=err,
                )
                warn_of_unchecked(failed=isinstance(exc, CorruptionError))
                if json_lines:
                    print_summary(ok=False, dest=target, counts=None, error=exc)
                return EXIT_FAIL
            if base_progress is not None:
                # The pass is over: the bar goes before the report lines, so it is
                # not drawn again under the summary.
                base_progress.close()
            if pred is not None and not selection.settled:
                if len(report) == 0 and selection.selects_nothing:
                    # Removed before the warning, whose -d hint looks for a directory
                    # named like the pattern.
                    _remove_empty_dirs(missing_dirs)
                    selection.report(err=err, dest_hint=True)
                    return EXIT_FAIL
                selection.report(err=err, dest_hint=True)
            if stripped is not None and stripped.skipped_any:
                if len(report) == 0:
                    _remove_empty_dirs(missing_dirs)
                    print(
                        f"archivey: --strip-components {strip} leaves nothing to "
                        "extract",
                        file=err,
                    )
                    if json_lines:
                        print_summary(
                            ok=False, dest=target, counts=ExtractCounts(0, 0, 0, 0, 0)
                        )
                    return EXIT_FAIL
                if stripped.left_out:
                    _report_left_out(stripped.left_out, strip, err=err)
            hoist = HoistResult(target)
            if plan.may_hoist and dry_run:
                # The hoist moves what the extraction wrote; a dry run wrote nothing.
                hoist = predict_hoist(target, report, overwrite=overwrite_enum, err=err)
            elif plan.may_hoist:
                hoist = maybe_hoist_single_root(
                    target, overwrite=overwrite_enum, err=err
                )
            warn_of_unchecked(
                # A file that the disk refused is no sign of damage.
                failed=any(
                    r.status is ExtractionStatus.FAILED
                    and isinstance(r.error, CorruptionError)
                    for r in report
                )
            )
            counts = report_extraction(
                report,
                target=target,
                verbose=verbose,
                err=err,
                extra_renamed=hoist.renamed,
                dest_label=hoist.dest_label,
                moves=hoist.moves,
                dry_run=dry_run,
            )
            code = _exit_for_outcomes(
                blocked=counts.blocked, failed=counts.failed, hoist_ok=hoist.ok
            )
            if json_lines:
                for result in report:
                    paths = final_paths(result, target, hoist.moves)
                    write_json_line(
                        extraction_record(result, paths=paths, found=found), out
                    )
                if not hoist.ok:
                    # What did not move is here; a member that did has its own path.
                    final_dest = hoist.target
                elif hoist.moves is not None:
                    final_dest = target.parent
                else:
                    final_dest = target
                print_summary(
                    ok=code == EXIT_OK,
                    dest=final_dest,
                    counts=counts,
                    error=hoist.error,
                )
            return code
        finally:
            if base_progress is not None:
                base_progress.close()
