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
import warnings
from pathlib import Path
from typing import TextIO

from archivey import ExtractionPolicy
from archivey.cli.choices import from_cli_choice
from archivey.cli.common import (
    open_for_cli,
    outer_format_for,
    reject_empty_path,
)
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_POLICY
from archivey.cli.extract_report import report_extraction
from archivey.cli.filters import MemberSelection
from archivey.cli.format import escape_path, format_error_detail
from archivey.cli.hoist import HoistResult, maybe_hoist_single_root, predict_hoist
from archivey.cli.logging_config import member_skips_reported_elsewhere
from archivey.cli.password import resolve_password
from archivey.cli.progress import ProgressCallback, make_progress_callback
from archivey.cli.smart_dest import SmartDestPlan, UrlName, resolve_smart_dest
from archivey.cli.sources import (
    http_error_type,
    is_remote,
    resolve_archive,
    url_file_name,
)
from archivey.config import ArchiveyConfig, PasswordInput
from archivey.exceptions import ArchiveyError
from archivey.types import (
    AbortOn,
    ExtractionProgress,
    OnBlockedStr,
    OnError,
    OnProblemStr,
    OverwritePolicy,
)


def _problem_handling(
    stop_on_error: bool,
    abort_on: list[str] | None,
    *,
    err: TextIO,
    keep_partial: bool = False,
) -> tuple[
    OnProblemStr | None, OnError | None, OnBlockedStr | None, frozenset[AbortOn] | None
]:
    """The ``extract_all()`` problem keywords for ``--stop-on-error`` and ``--abort-on``.

    Returns ``(on_problem, on_error, on_blocked, abort_on)``, with either the first or
    the other three set. Without a flag the command tries every member and reports the
    rest itself (exit 3 for refusals, 1 for failures), so it asks for
    ``on_problem="continue"`` and gets the report back. ``--stop-on-error`` is
    ``on_problem="stop"``. ``--abort-on`` is deprecated: ``blocked-member`` acts as
    ``--stop-on-error``, and the name events keep their old meaning through the
    deprecated keywords until 0.7.0. ``keep_partial`` (``--salvage``) keeps the bytes
    of a member whose data fails part-way where the run goes on past it:
    ``on_problem="keep_partial"``, or ``OnError.KEEP_PARTIAL`` on the deprecated path.
    """
    events = frozenset(from_cli_choice(AbortOn, item) for item in abort_on or ())
    if events:
        advice = []
        if AbortOn.BLOCKED_MEMBER in events:
            advice.append(
                "use --stop-on-error for blocked-member, which now stops at the "
                "first failed or refused member."
            )
        if events - {AbortOn.BLOCKED_MEMBER}:
            advice.append("name-collision and name-sanitized have no replacement.")
        print(
            "archivey: --abort-on is deprecated; "
            + " ".join(advice)
            + " archivey 0.7.0 removes --abort-on.",
            file=err,
        )
    if AbortOn.BLOCKED_MEMBER in events:
        stop_on_error = True
    name_events = events - {AbortOn.BLOCKED_MEMBER}
    if not name_events:
        if stop_on_error:
            return "stop", None, None, None
        return ("keep_partial" if keep_partial else "continue"), None, None, None
    if stop_on_error:
        name_events |= {AbortOn.BLOCKED_MEMBER}
    return (
        None,
        (
            OnError.STOP
            if stop_on_error
            else OnError.KEEP_PARTIAL
            if keep_partial
            else OnError.CONTINUE
        ),
        "skip",
        name_events,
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
    password: str | None,
    track_io: bool,
    config: ArchiveyConfig | None = None,
    hide_progress: bool,
    verbose: bool,
    stop_on_error: bool = False,
    abort_on: list[str] | None = None,
    dry_run: bool = False,
    outer: bool = False,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run ``archivey extract`` and return its exit code.

    The string options are the command-line spellings (``policy``, ``overwrite``,
    ``abort_on``); ``dest`` is ``-d``, or ``None`` for the default destination. Every
    line goes to ``err``: the extracted files are the output.
    """
    del out  # extract reports to stderr; files go to the filesystem
    # On the strings, before Path() turns "" into ".". The stdin token "-" is
    # refused by open_for_cli below.
    reject_empty_path(archive, arg="archive")
    if dest is not None:
        reject_empty_path(dest, arg="--dest")
    err = err if err is not None else sys.stderr
    pwd: PasswordInput = resolve_password(password)
    selection = MemberSelection(patterns, exclude, exact=exact)
    pred = selection.predicate
    policy_enum = from_cli_choice(ExtractionPolicy, policy)
    overwrite_enum = from_cli_choice(OverwritePolicy, overwrite)
    on_problem, on_error, on_blocked, abort_on_events = _problem_handling(
        stop_on_error,
        abort_on,
        err=err,
        # --salvage: a member salvage found may be cut by the damage after it.
        keep_partial=config is not None and config.salvage is not None,
    )
    # --outer opens the compression layer as a one-file archive: its member is the
    # tar of a .tar.gz, so the extraction writes that file, as gunzip -k would.
    fmt = (
        outer_format_for(archive, patterns, exclude, config=config, verb="extract")
        if outer
        else None
    )
    base_progress: ProgressCallback | None = make_progress_callback(
        hide_progress=hide_progress, stream=err
    )
    if base_progress is not None:
        # Every stderr line clears the status line and the bar first.
        err = base_progress.guard(err)

    with open_for_cli(
        archive,
        password=pwd,
        track_io=track_io,
        config=config,
        err=err,
        format=fmt,
        # The reads of the archive's file: a status line until the first member, and
        # the bar's position when the members' total size is unknown.
        progress=base_progress,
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
                else Path(archive)
            )
            plan = resolve_smart_dest(reader, named, pred=pred)
            if plan.target != Path("."):
                verb = "would extract" if dry_run else "extracting"
                print(f"{verb} into {escape_path(plan.target)}/", file=err)
        target = plan.target

        # Under STOP, extract_all raises without returning a report — track how
        # many members were extracted / blocked before the stop via progress.
        members_extracted = 0
        members_blocked = 0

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
                with member_skips_reported_elsewhere(), warnings.catch_warnings():
                    # --abort-on name-* still passes the deprecated keywords until
                    # 0.7.0; the command printed its own deprecation line for it.
                    # Only that warning is hidden, and only on that path.
                    if on_problem is None:
                        warnings.filterwarnings(
                            "ignore",
                            message=r"extract_all\((on_error|on_blocked|abort_on)=",
                            category=DeprecationWarning,
                        )
                    report = reader.extract_all(
                        target,
                        members=pred,
                        policy=policy_enum,
                        overwrite=overwrite_enum,
                        on_progress=on_progress,
                        dry_run=dry_run,
                        on_problem=on_problem,
                        on_error=on_error,
                        on_blocked=on_blocked,
                        abort_on=abort_on_events,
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
            hoist = HoistResult(target)
            if plan.may_hoist and dry_run:
                # The hoist moves what the extraction wrote; a dry run wrote nothing.
                hoist = predict_hoist(target, report, overwrite=overwrite_enum, err=err)
            elif plan.may_hoist:
                hoist = maybe_hoist_single_root(
                    target, overwrite=overwrite_enum, err=err
                )
            blocked, failed = report_extraction(
                report,
                target=target,
                verbose=verbose,
                err=err,
                extra_renamed=hoist.renamed,
                dest_label=hoist.dest_label,
                moves=hoist.moves,
                dry_run=dry_run,
            )
            return _exit_for_outcomes(blocked=blocked, failed=failed, hoist_ok=hoist.ok)
        finally:
            if base_progress is not None:
                base_progress.close()
