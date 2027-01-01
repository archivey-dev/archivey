"""``test`` / ``t`` verb — full-read integrity check.

``main`` calls :func:`run_test`. It reads every selected member's data in one pass,
which checks each stored digest as the bytes go by, then verifies the symlinks whose
stored target the pass could not read (:func:`_link_needs_verification`), and runs the
checks that no member's read reaches (:func:`_run_unread_checks`). The summary
counts members that passed, failed, were not tested, and were read without a digest
to check them against, and the signs of damage that failed no check, such as a TAR's
missing end marker; any but the first makes the exit code 1.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import BinaryIO, TextIO, cast

from archivey import ArchiveReader
from archivey.cli.common import open_for_cli, outer_format_for, salvage_finds
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK
from archivey.cli.filters import MemberSelection
from archivey.cli.format import escape_member_name, format_error_detail
from archivey.cli.json_output import (
    diagnostic_records,
    error_record,
    member_record,
    write_json_line,
)
from archivey.cli.logging_config import cli_opens_members
from archivey.cli.member_reads import (
    PassProgress,
    fault_types,
    indexed_totals,
    read_member,
    same_fault,
)
from archivey.cli.password import CliPassword, resolve_password
from archivey.cli.progress import ProgressCallback, make_progress_callback
from archivey.config import ArchiveyConfig, PasswordInput
from archivey.diagnostics import DiagnosticCode, DiagnosticGroup
from archivey.exceptions import (
    ArchiveyUsageError,
    LinkTargetNotFoundError,
    PackageNotInstalledError,
    ReadError,
    UnsupportedFeatureError,
)
from archivey.reader import ForwardArchiveReader
from archivey.types import ArchiveMember, MemberType

# Codes saying a digest went unchecked: the bytes were read but nothing confirmed them,
# so the run is not a clean verification. Archive-level digests count too, such as
# a gzip trailer past the trailing-data scan bound.
_UNVERIFIED_CODES = (
    DiagnosticCode.DIGEST_UNVERIFIABLE,
    DiagnosticCode.ENCRYPTED_MEMBER_UNVERIFIED,
)

# Codes saying the archive is damaged or possibly incomplete, though no member failed.
# ``VerifyReport.ok`` is false for them too. Two are judged elsewhere: an unchecked
# digest above, and a link without a target by ``_link_needs_verification``, which fails
# it unless the archive never recorded one.
_DAMAGE_CODES = tuple(
    code
    for code in DiagnosticCode
    if code.group is DiagnosticGroup.DAMAGE
    and code not in _UNVERIFIED_CODES
    and code is not DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE
)


# Prints what became of one member under ``--json``: its status and its error's record.
_Record = Callable[[ArchiveMember, str, Mapping[str, object] | None], None]


def _no_record(
    member: ArchiveMember, status: str, error: Mapping[str, object] | None
) -> None:
    """The :data:`_Record` of a run without ``--json``."""


def run_test(
    *,
    archive: str,
    patterns: list[str],
    exclude: list[str],
    exact: bool = False,
    verbose: bool,
    password: CliPassword,
    track_io: bool,
    config: ArchiveyConfig | None = None,
    hide_progress: bool = False,
    outer: bool = False,
    json_lines: bool = False,
    stdin: BinaryIO | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run ``archivey test`` and return its exit code.

    Every line goes to ``err``. ``json_lines`` adds JSON on ``out``: an object for each
    selected member, then one with the summary.
    """
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    pwd: PasswordInput = resolve_password(password)
    selection = MemberSelection(patterns, exclude, exact=exact)

    members_total: int | None = None
    # --outer tests the compression layer alone, as gzip -t does: the one member is
    # the whole decompressed stream, checked against the codec's own trailer.
    fmt = (
        outer_format_for(
            archive, patterns, exclude, stdin=stdin, config=config, verb="test"
        )
        if outer
        else None
    )
    on_progress: ProgressCallback | None = make_progress_callback(
        hide_progress=hide_progress, stream=err
    )
    if on_progress is not None:
        # Every stderr line clears the status line and the bar first.
        err = on_progress.guard(err)
        out = on_progress.guard_output(out)
    found, note_found = salvage_finds()

    def print_record(
        member: ArchiveMember, status: str, error: Mapping[str, object] | None
    ) -> None:
        line = member_record(member, found=found)
        line["status"] = status
        line["error"] = error
        write_json_line(line, out)

    record: _Record = print_record if json_lines else _no_record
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
        progress=on_progress,
        on_diagnostic=note_found,
        reopens=True,
    ) as reader:
        indexed = reader.members_report_if_available()
        total_bytes: int | None = None
        if indexed is not None:
            # A complete free index settles the patterns before the run. One that ends
            # in damage settles nothing, but its members still give the totals. When
            # the patterns are not settled, the run's own pass offers each member to
            # them (see the end of the pass).
            selected = selection.settle_from(indexed, err=err)
            if selection.settled and selection.selects_nothing:
                return EXIT_FAIL
            members_total, total_bytes = indexed_totals(selected)

        progress = PassProgress(members_total=members_total, total_bytes=total_bytes)
        try:
            result = _run_pass(
                reader,
                selection,
                progress=progress,
                on_progress=on_progress,
                record=record,
                verbose=verbose,
                err=err,
            )
        finally:
            if on_progress is not None:
                on_progress.close()

        # Decided only now: a 7z or RAR4 link's target is member data the pass reads
        # at its end, in either reader mode, so which links need this is known only
        # once the pass is over. A target the pass read was checked by that read, as
        # listing checks a ZIP link's, and the link is skipped like a ZIP link. Only a
        # link the pass could not read a target for is opened again here.
        unverified: list[ArchiveMember] = []
        for link in result.links:
            if _link_needs_verification(link):
                unverified.append(link)
                continue
            record(link, "no_data", None)
            if verbose:
                print(f"skip {escape_member_name(link.name)}", file=err)
        if members_total is not None:
            members_total += len(unverified)
        # Only 7z and RAR4 leave a link to verify, and neither opens in the pipe mode
        # the CLI uses for a pipe, so ``reader`` is open for random access here.
        # The cast states that for the type checker only. If that stops holding,
        # ``open()`` on the streaming reader raises ``ArchiveyUsageError``, which
        # ``_verify_links`` catches so the link counts as a FAIL instead of ending the
        # run with a traceback.
        links_failed = _verify_links(
            cast(ArchiveReader, reader),
            unverified,
            record=record,
            verbose=verbose,
            err=err,
        )
        # Taken before the checks below read members again, which would count what those
        # reads report twice.
        diagnostics = reader.diagnostics
        checks_failed = unchecked = 0
        # A digest reported as unchecked also leaves members below what they can reach,
        # and it fails the run already.
        reported = any(diagnostics.counts.get(code) for code in _UNVERIFIED_CODES)
        if not (result.ended_early or reported):
            checks_failed, unchecked = _run_unread_checks(
                reader,
                result,
                announce=on_progress is not None,
                record=record,
                err=err,
            )
        failed = result.failed + links_failed + checks_failed
        ok = len(result.passed) + len(unverified) - links_failed - checks_failed

        # Without a complete index, the pass that just ran offered every member to the
        # patterns. Only the generator raising ends that pass early and leaves later
        # members unseen; a failure inside one member's read does not. So the
        # patterns are judged after any pass that reached its end.
        if (
            not selection.settled
            and not result.ended_early
            and selection.report(err=err)
        ):
            return EXIT_FAIL

        # Each such diagnostic was already logged with its reason, so the summary only
        # counts them. ``counts`` includes the codes the policy ignores, which are left
        # out here as ``VerifyReport.ok`` leaves them out.
        ignored = (config or ArchiveyConfig()).diagnostic_policy.ignore
        counts = {
            code: count
            for code, count in diagnostics.counts.items()
            if code not in ignored
        }
        not_verified = unchecked + sum(
            counts.get(code, 0) for code in _UNVERIFIED_CODES
        )
        damage_signs = sum(counts.get(code, 0) for code in _DAMAGE_CODES)
        if result.untested_dirs and members_total is None:
            # No index counted them in advance: count the skipped directories here,
            # so they show as not tested either way.
            members_total = ok + failed + result.untested_dirs

    # An untested remainder or an unchecked digest is an incomplete verification, and a
    # sign of damage means the archive may not be whole.
    not_tested = _not_tested(ok=ok, failed=failed, members_total=members_total)
    clean = not (failed or not_tested or not_verified or damage_signs)
    if json_lines:
        write_json_line(
            {
                "summary": {
                    "ok": clean,
                    "passed": ok,
                    "failed": failed,
                    "not_tested": not_tested,
                    "not_verified": not_verified,
                    "damage_signs": damage_signs,
                    "error": result.stop,
                    "diagnostics": diagnostic_records(diagnostics.retained),
                }
            },
            out,
        )
    print(
        _test_summary(
            ok=ok,
            failed=failed,
            members_total=members_total,
            not_verified=not_verified,
            damage_signs=damage_signs,
        ),
        file=err,
    )
    return EXIT_OK if clean else EXIT_FAIL


@dataclass
class _PassResult:
    """What the pass over the members' data found."""

    # The members that read to their end without an error.
    passed: list[ArchiveMember] = field(default_factory=list)
    failed: int = 0
    # Directories holding data archivey cannot decode: skipped, not failed.
    untested_dirs: int = 0
    # The pass raised, so later members were never offered.
    ended_early: bool = False
    # The record of the error it raised, for ``--json``.
    stop: Mapping[str, object] | None = None
    # Links whose target the pass had not read when it yielded them.
    links: list[ArchiveMember] = field(default_factory=list)


def _run_pass(
    reader: ForwardArchiveReader,
    selection: MemberSelection,
    *,
    progress: PassProgress,
    on_progress: ProgressCallback | None,
    record: _Record,
    verbose: bool,
    err: TextIO,
) -> _PassResult:
    """Read the data of every selected member in one pass, printing each failure."""
    result = _PassResult()
    # The error the member read that just ran raised, or None once the pass yields
    # another member. A pass that raises right after a failed member read is
    # ending on the fault that member already reported, whether it raises the same
    # object (a truncated compressed TAR) or a new, equal one (a truncated plain
    # TAR): it gets a stop notice and is not counted a second time. Requiring the
    # failure to be the immediately preceding read is safe: a stream that re-raises
    # a parked fault fails the next read as well, so no member reads cleanly
    # between the failure and the end of the pass.
    member_error: BaseException | None = None
    # Manual iteration so open-time failures (wrong password, corrupt header)
    # count as FAIL and still reach the summary. A member's data error is
    # raised from its own stream read and the pass goes on, solid archives
    # included. Of the damage cases, only damage to the archive's structure (a
    # cut TAR, a failed compressed TAR stream) makes the pass raise; so can non-damage
    # errors such as a ListingLimits bound. Further next() then yields StopIteration and
    # the remaining members are reported "not tested".
    # The ``with`` ends the pass here, deterministically, whatever leaves the
    # loop (Ctrl-C, a broken stderr pipe), rather than leaving a suspended
    # pass for ``reader.close()`` or the garbage collector to end while the
    # error travels up to ``main()``.
    with reader.stream_members(selection.predicate) as it:
        while True:
            try:
                member, stream = next(it)
            except StopIteration:
                return result
            except BrokenPipeError:
                # A progress line lost its reader: not a fault of the pass.
                raise
            except fault_types() as exc:
                result.ended_early = True
                result.stop = error_record(exc)
                if member_error is None:
                    result.failed += 1
                    print(f"FAIL: {format_error_detail(exc)}", file=err)
                else:
                    if not same_fault(exc, member_error):
                        print(f"archivey: {format_error_detail(exc)}", file=err)
                    print(
                        "test stopped; remaining members were not tested",
                        file=err,
                    )
                continue
            member_error = None

            if stream is None and _link_needs_verification(member):
                # Verified after the pass: the reader refuses an open() while
                # stream_members() is running.
                result.links.append(member)
                continue
            if stream is None:
                # No data to verify: a link, a special entry, a tombstone, a
                # directory that declares no data, or a bit-3 ZIP directory
                # read from a pipe, whose size arrives after its data. Left
                # out of the counts. A directory that declares data gets a
                # stream and is read like a file, as `unzip -t` tests it.
                record(member, "no_data", None)
                if verbose:
                    print(f"skip {escape_member_name(member.name)}", file=err)
                continue
            member_error = _test_member(
                stream,
                member,
                result,
                progress=progress,
                on_progress=on_progress,
                record=record,
                verbose=verbose,
                err=err,
            )


def _test_member(
    stream: BinaryIO,
    member: ArchiveMember,
    result: _PassResult,
    *,
    progress: PassProgress,
    on_progress: ProgressCallback | None,
    record: _Record,
    verbose: bool,
    err: TextIO,
) -> BaseException | None:
    """Read ``member``'s data, count it in ``result`` and print its line.

    Returns the error its read raised, or ``None`` when it read cleanly.
    """
    try:
        member_bytes = read_member(stream, member, progress, on_progress)
        progress.files_done += 1
        if on_progress is not None:
            on_progress(progress.event(member, member_bytes))
        if verbose:
            print(f"OK   {escape_member_name(member.name)}", file=err)
    except BrokenPipeError:
        # The -v line or the progress bar lost its reader: not a member failure.
        # main() exits 141 for it, with no message.
        raise
    except fault_types() as exc:
        if member.is_dir and isinstance(
            exc, (UnsupportedFeatureError, PackageNotInstalledError)
        ):
            # A directory's data archivey cannot decode is not tested rather than
            # failed (DR-4), as `unzip -t` skips it: the archive extracts in full,
            # since the bytes are never written. A body that needs a password is an
            # EncryptionError and stays a failure, as for a file. The error is
            # returned so that a pass ending on this fault gets the stop notice, not
            # a second count.
            result.untested_dirs += 1
            verdict = "skip"
            status = "not_tested"
        else:
            result.failed += 1
            verdict = "FAIL"
            status = "failed"
        record(member, status, error_record(exc))
        print(
            f"{verdict} {escape_member_name(member.name)}: {format_error_detail(exc)}",
            file=err,
        )
        return exc
    # Counted after the member's last progress event and its -v line, the writes in
    # the ``try``: an OSError from either fails the member, and a member is counted
    # only once, OK or failed.
    result.passed.append(member)
    record(member, "ok", None)
    return None


def _run_unread_checks(
    reader: ForwardArchiveReader,
    result: _PassResult,
    *,
    announce: bool,
    record: _Record,
    err: TextIO,
) -> tuple[int, int]:
    """Run the checks that no member's read reaches, such as a DMG partition's
    checksum; return how many members that passed fail one, and how many have one that
    could not run.

    Only ``verify_all()`` runs them. A member that one covers is still below its
    ``verifiable`` level after a clean read. No other is, unless a diagnostic reported
    its digest as unchecked, and then the caller skips this call. So for any other
    archive nothing is read again. One failed check can cover every member: it gets one
    ``FAIL`` line, and each member another record. ``announce`` prints a line first: the
    progress bar has ended, and this can take as long as the pass did.
    """
    unproven = {id(m) for m in result.passed if m.verified < m.verifiable}
    if not unproven:
        return 0, 0
    if announce:
        print("checking the checksums that cover more than one file...", file=err)
    try:
        failures = reader.verify_all().failures
    except ArchiveyUsageError:
        # A forward-only reader has had its one pass.
        return 0, len(unproven)
    except BrokenPipeError:
        raise
    except fault_types() as exc:
        # The checks did not finish, so nothing proves these members.
        failures = tuple((m, exc) for m in result.passed if id(m) in unproven)
    covered: dict[int, tuple[BaseException, int]] = {}
    failed = 0
    for member, exc in failures:
        if id(member) not in unproven:
            continue
        failed += 1
        record(member, "failed", error_record(exc))
        _, count = covered.get(id(exc), (exc, 0))
        covered[id(exc)] = (exc, count + 1)
    for exc, count in covered.values():
        members = "1 member" if count == 1 else f"{count} members"
        print(f"FAIL {members}: {format_error_detail(exc)}", file=err)
    return failed, 0


def _verify_links(
    reader: ArchiveReader,
    links: Sequence[ArchiveMember],
    *,
    record: _Record,
    verbose: bool,
    err: TextIO,
) -> int:
    """Verify each of ``links`` with :func:`_verify_link`; return how many failed.

    A failure gets a ``FAIL`` line, and under ``verbose`` a pass gets an ``OK`` line.
    """
    failed = 0
    for link in links:
        try:
            with cli_opens_members():
                _verify_link(reader, link)
        except BrokenPipeError:
            raise
        except (ArchiveyUsageError, *fault_types()) as exc:
            failed += 1
            record(link, "failed", error_record(exc))
            print(
                f"FAIL {escape_member_name(link.name)}: {format_error_detail(exc)}",
                file=err,
            )
        else:
            record(link, "ok", None)
            if verbose:
                print(f"OK   {escape_member_name(link.name)}", file=err)
    return failed


def _link_needs_verification(member: ArchiveMember) -> bool:
    """Whether ``member`` is a symlink whose stored target has not been read cleanly.

    A ZIP, 7z or RAR4 symlink keeps its target in the member's data. Listing reads and
    checks that data, so a link listed with a target has passed its check. A link
    listed without one either records no target at all
    (``ArchiveMember.link_target_unrecorded``: not a fault, and ``extract`` reports it
    as ``LINK_TARGET_UNAVAILABLE``) or has a target that the read could not produce:
    damaged, encrypted, or out of reach. ``extract`` fails the second kind, so ``test``
    does too.
    """
    return (
        member.type is MemberType.SYMLINK
        and member.link_target is None
        and not member.link_target_unrecorded
    )


def _verify_link(reader: ArchiveReader, member: ArchiveMember) -> None:
    """Read ``member``'s stored target again, raising what the read raises.

    ``open()`` reads a link's target before it follows the link, and that read raises
    the fault that listing only reported. Once the target is read, the rest is about
    where the link points, not about this member's data: a target outside the archive,
    a link cycle, or a directory is not a fault, and a target inside it is verified as
    a member of its own. Those errors are the only ones ignored; any other error is
    raised, such as a target member that cannot be decoded.
    """
    try:
        reader.open(member).close()
    except (ReadError, ArchiveyUsageError) as exc:
        # ``open()`` sets ``link_target`` once it has read the stored target, so a
        # target still ``None`` means the error came from this member's own data.
        if member.link_target is None or not _is_link_destination_error(exc):
            raise


def _is_link_destination_error(exc: ReadError | ArchiveyUsageError) -> bool:
    """Whether ``exc``, raised by ``open()`` after it read the link's own target, is
    about where the link points rather than about any data.

    A target that names no member, or a chain of links that loops, is a
    ``LinkTargetNotFoundError``. A link that resolves to a directory, an anti-item or
    an OTHER member is a usage error that carries ``refused_member_type``: ``open()``
    refuses to return bytes for it. Any other usage error is raised.
    """
    if isinstance(exc, LinkTargetNotFoundError):
        return True
    return isinstance(exc, ArchiveyUsageError) and exc.refused_member_type is not None


def _not_tested(*, ok: int, failed: int, members_total: int | None) -> int:
    """Untested remainder of an indexed selection; ``0`` when unknown or none.

    The summary line and the exit code both read this, so they cannot disagree.
    """
    if members_total is None:
        return 0
    return max(members_total - ok - failed, 0)


def _test_summary(
    *,
    ok: int,
    failed: int,
    members_total: int | None,
    not_verified: int = 0,
    damage_signs: int = 0,
) -> str:
    """Format the quiet test summary, with the untested remainder, the unchecked
    digests and the signs of damage when there are any.
    """
    summary = f"{ok} OK, {failed} failed"
    not_tested = _not_tested(ok=ok, failed=failed, members_total=members_total)
    if not_tested:
        summary += f", {not_tested} not tested"
    if not_verified:
        summary += f", {not_verified} not verified"
    if damage_signs:
        summary += f", {damage_signs} sign{'s' if damage_signs != 1 else ''} of damage"
    return summary
