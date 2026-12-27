"""What ``extract`` prints once the members are written.

:func:`report_extraction` prints a line for each rename, overwrite skip, block and
failure (superseded entries only under ``--verbose``), then the summary.
"""

from __future__ import annotations

from pathlib import Path, PurePath
from typing import NamedTuple, TextIO

from archivey import ExtractionReport
from archivey.cli.format import escape_member_name, escape_path, format_error_detail
from archivey.cli.hoist import Moves, dry_run_top_level, is_real_dir
from archivey.types import (
    ExtractionResult,
    ExtractionStatus,
    MemberType,
    NameRewrite,
)


class ExtractCounts(NamedTuple):
    """The numbers of the summary line."""

    extracted: int
    renamed: int
    skipped: int
    blocked: int
    failed: int


def _summary_dest_label(
    target: Path, report: ExtractionReport, *, dry_run: bool = False
) -> str:
    """Closing summary destination; prefer the single extracted top when dest is cwd.

    The single top is the name the run wrote, which a rename can move off the member's
    own name: naming the member's would point at the operator's file. Returned
    terminal-safe: the top, the operator's ``-d`` and a wrapper named after the archive
    file can all carry control bytes, and this is the last line the operator reads.

    A dry run wrote nothing to look at, so it answers from what its scratch tree held,
    which is what a real run's extracted results hold: the target is a directory the
    run would create, and the single top's kind is the one the scratch tree gave it."""
    if target != Path("."):
        if dry_run or target.is_dir():
            return f"{escape_path(target)}/"
        return escape_path(target)
    if dry_run:
        tops = dict(dry_run_top_level(report))
    else:
        written = (
            _relative_name(r.path, target) or r.member.name.strip("/")
            for r in report
            if r.status is ExtractionStatus.EXTRACTED
        )
        # The kind is read from disk below, once there is a single top.
        tops = dict.fromkeys({name.split("/", 1)[0] for name in written} - {""}, False)
    if len(tops) != 1:
        return "."
    ((only, is_dir),) = tops.items()
    if not dry_run:
        is_dir = is_real_dir(Path(only))
    return f"{escape_member_name(only)}/" if is_dir else escape_member_name(only)


def _follows_renamed_dir(
    requested: Path, path: Path, renamed_dirs: dict[Path, Path]
) -> bool:
    """Whether ``requested`` -> ``path`` only moved with its nearest renamed ancestor
    directory: the same tail under that directory's written name."""
    for ancestor in requested.parents:
        renamed_to = renamed_dirs.get(ancestor)
        if renamed_to is not None:
            return path == renamed_to / requested.relative_to(ancestor)
    return False


def _implied_dir_rename(requested: Path, path: Path) -> tuple[Path, Path] | None:
    """The directory rename that ``requested`` -> ``path`` only followed, or ``None``:
    the one ancestor whose name differs, with the same tail below it.

    A parent the archive implies but does not store has no result of its own, so
    when the library renames it (``foo/x`` -> ``foo (1)/x``) only its members show
    the rename."""
    if len(requested.parts) != len(path.parts):
        return None
    for i, (asked, written) in enumerate(zip(requested.parts, path.parts)):
        if asked != written:
            if i == len(requested.parts) - 1:
                return None  # the member's own name: its own rename
            if requested.parts[i + 1 :] != path.parts[i + 1 :]:
                return None
            return Path(*requested.parts[: i + 1]), Path(*path.parts[: i + 1])
    return None


def report_extraction(
    report: ExtractionReport,
    *,
    target: Path,
    verbose: bool,
    err: TextIO,
    extra_renamed: int = 0,
    dest_label: str | None = None,
    moves: Moves | None = None,
    dry_run: bool = False,
) -> ExtractCounts:
    """Print rename notices + a closing summary from the library report.

    Per-member paths are named relative to ``target``, the directory extracted into.
    ``moves`` is what the hoist did to the entries it moved out of ``target``
    (:class:`Moves`): a path under one is named where the move put it, relative to
    ``target``'s parent.

    ``extra_renamed`` folds in collisions the post-extract hoist renamed (the library
    report covers only the wrapper extraction, which is collision-free by
    construction). ``dest_label`` is the hoist's own account of where the content
    landed, which the report — written before the hoist moved anything — cannot
    know.

    Under ``dry_run`` the per-member lines are the same, since they say what the
    extraction decided, and the summary says that nothing was written. Its destination
    is the target as named: the disk cannot say more, because nothing landed there.

    Returns the summary's counts, for the exit code and ``--json``.
    """
    extracted = 0
    renamed = extra_renamed
    skipped = 0
    blocked = 0
    failed = 0
    rerooted = 0
    renamed_dirs, implied_dirs = _directory_renames(report)

    def shown(path: Path | None) -> str:
        """``path`` as the line names it."""
        return escape_member_name(_relative_name(path, target, moves))

    for result in report:
        status = result.status
        if status is ExtractionStatus.EXTRACTED:
            extracted += 1
            if (
                result.requested_path is not None
                and implied_dirs
                and not result.member.is_anti
            ):
                implied = _pop_implied_dir_rename(
                    result.requested_path, renamed_dirs, implied_dirs
                )
                if implied is not None:
                    asked, written = implied
                    renamed += 1
                    print(f"renamed: {shown(asked)} -> {shown(written)}", file=err)
            landed = _relative_name(result.path, target, moves)
            if _is_own_rename(result, renamed_dirs):
                renamed += 1
                # Renames change where data lives — always report them.
                print(
                    f"renamed: {shown(result.requested_path)} -> "
                    f"{escape_member_name(landed)}",
                    file=err,
                )
            elif verbose and not _hoist_renamed(result.path, target, moves):
                # A member the hoist renamed has the hoist's ``renamed:`` line instead,
                # as a member that extraction renamed has its own.
                print(
                    f"extracted: {escape_member_name(result.member.name)}",
                    file=err,
                )
            if _report_written(result, landed, verbose=verbose, err=err):
                rerooted += 1
        elif status is ExtractionStatus.OVERWRITTEN:
            # Written, then clobbered by a later member. Not counted as extracted: its
            # content is not what is on disk. Always reported — data was lost.
            skipped += 1
            where = _escaped_where(result, target, moves)
            print(f"overwritten: {where}", file=err)
        elif status is ExtractionStatus.NOT_OVERWRITTEN:
            skipped += 1
            # Overwrite-skips change outcomes under --overwrite skip; always note.
            where = _escaped_where(result, target, moves)
            print(f"not overwritten: {where}", file=err)
        elif status is ExtractionStatus.LINK_TARGET_UNAVAILABLE:
            skipped += 1
            # The archive described a link it never recorded a target for, so there was
            # nothing to write. Always reported: the tree the user gets is missing an
            # entry the listing showed them.
            where = _escaped_where(result, target, moves)
            print(f"link target unavailable: {where}", file=err)
        elif status is ExtractionStatus.SUPERSEDED:
            skipped += 1  # count superseded entries alongside skipped in summary
            if verbose:
                print(
                    f"superseded: {escape_member_name(result.member.name)}",
                    file=err,
                )
        elif status is ExtractionStatus.BLOCKED:
            blocked += 1
            print(
                f"blocked: {escape_member_name(result.member.name)}"
                f"{_error_suffix(result)}",
                file=err,
            )
        elif status is ExtractionStatus.FAILED:
            failed += 1
            print(
                f"failed: {escape_member_name(result.member.name)}"
                f"{_error_suffix(result)}",
                file=err,
            )

    if rerooted:
        print(
            f"re-rooted {rerooted} absolute member name{'s' if rerooted != 1 else ''}"
            " inside the destination",
            file=err,
        )
    if dry_run:
        # Only a dry run: its product is the report, so how close the archive came to
        # the limits is what the caller ran it for. Before the summary, which stays
        # last.
        usage = _usage_line(report)
        if usage is not None:
            print(usage, file=err)
    if dest_label is None:
        dest_label = _summary_dest_label(target, report, dry_run=dry_run)
    print(
        f"{'dry run, nothing written: ' if dry_run else ''}"
        f"{extracted} extracted, {renamed} renamed, {skipped} skipped"
        f"{f', {blocked} blocked' if blocked else ''}"
        f"{f', {failed} failed' if failed else ''}"
        f" → {dest_label}",
        file=err,
    )
    return ExtractCounts(extracted, renamed, skipped, blocked, failed)


def final_paths(
    result: ExtractionResult, target: Path, moves: Moves | None
) -> dict[str, Path | None]:
    """The paths of ``result`` as the hoist left them, for ``--json``.

    ``requested_path`` loses the wrapper the hoist emptied, but keeps the name from
    before any rename, so it differs from ``path`` exactly when the member was renamed.
    """

    def moved(path: Path | None) -> Path | None:
        relative = _in_target(path, target)
        if relative is None or moves is None:
            return path
        return target.parent / moves.place(relative)

    path, requested = moved(result.path), result.requested_path
    relative = _in_target(requested, target)
    if relative is not None and moves is not None and moves.left_in is None:
        requested = target.parent / relative
    return {
        "path": path,
        "requested_path": requested,
        "collided_with": moved(result.collided_with),
    }


def _report_written(
    result: ExtractionResult, landed: str, *, verbose: bool, err: TextIO
) -> bool:
    """Say where a written member differs from the archive in mode or spelling.

    ``landed`` is the path the lines name it by, not yet escaped. Returns whether it
    was re-rooted, which the caller counts.
    """
    if result.kept_mode is not None:
        # The directory was already there: it kept its own mode, not the
        # archive's. Reported because the tree differs from the archive.
        print(
            f"kept existing directory's mode {result.kept_mode:04o}: "
            f"{escape_member_name(landed) or '.'}",
            file=err,
        )
    # A portable rewrite is a different event from a collision rename: the member
    # landed where it asked to, under a different spelling. Always reported, for
    # the same reason as a rename — the on-disk name is not the archive's.
    # A re-root is the exception: a ``tar -P`` backup re-roots every member, so
    # re-roots are counted and reported once, as GNU tar does, and listed per
    # member only under --verbose. A portable rewrite on top of a re-root goes
    # with it: the result carries one ``presented_name`` for both, so the
    # verbose line shows both under the re-root's label.
    if result.presented_name is None:
        return False
    is_rerooted = NameRewrite.REROOTED in result.rewrites
    if not is_rerooted or verbose:
        # ``presented_name`` is the full relative name, so the arrow's other
        # side must be too: a basename would print ``dir/foo. -> foo`` and
        # invent a destination the member never had.
        label = "re-rooted" if is_rerooted else "name rewritten"
        print(
            f"{label}: {escape_member_name(result.presented_name)} -> "
            f"{escape_member_name(landed)}",
            file=err,
        )
    return is_rerooted


def _directory_renames(
    report: ExtractionReport,
) -> tuple[dict[Path, Path], dict[Path, Path]]:
    """Every directory rename in the run, as ``(all_renames, implied_renames)``.

    Both map a requested path to the path written. A member inside a renamed
    directory follows it (``dd/f`` -> ``dd (1)/f``) and so also reports
    ``requested_path != path``; that is the directory's one rename, not a new one, and
    :func:`report_extraction` reads ``all_renames`` to tell the two apart. They are
    collected before the report is walked, as the result that carries the rename is
    not always first: with the directory stored twice, it is the later copy, after the
    members written between the two.

    A renamed directory the archive only implies has no result of its own, so its
    rename is taken from the members that followed it. ``implied_renames`` holds
    those, also included in ``all_renames``; the report prints each one once, at the
    first member under it (:func:`_pop_implied_dir_rename`).
    """
    renamed_dirs = {
        r.requested_path: r.path
        for r in report.results
        if r.member.type is MemberType.DIRECTORY
        and r.requested_path is not None
        and r.path is not None
        and r.requested_path != r.path
    }
    implied_dirs: dict[Path, Path] = {}
    for r in report.results:
        if (
            r.status is ExtractionStatus.EXTRACTED
            and r.requested_path is not None
            and r.path is not None
            and not r.member.is_anti
            and not _follows_renamed_dir(r.requested_path, r.path, renamed_dirs)
        ):
            implied = _implied_dir_rename(r.requested_path, r.path)
            if implied is not None:
                asked, written = implied
                implied_dirs.setdefault(asked, written)
    renamed_dirs.update(implied_dirs)
    return renamed_dirs, implied_dirs


def _pop_implied_dir_rename(
    requested: Path,
    renamed_dirs: dict[Path, Path],
    implied_dirs: dict[Path, Path],
) -> tuple[Path, Path] | None:
    """The implied directory rename to print before the member at ``requested``.

    Only ``requested``'s nearest renamed ancestor counts. Its rename is removed from
    ``implied_dirs`` so it prints once. ``None`` when no ancestor was renamed, or when
    the nearest one's rename has a result of its own or was already printed.
    """
    for ancestor in requested.parents:
        if ancestor in renamed_dirs:
            renamed_to = implied_dirs.pop(ancestor, None)
            return None if renamed_to is None else (ancestor, renamed_to)
    return None


def _is_own_rename(result: ExtractionResult, renamed_dirs: dict[Path, Path]) -> bool:
    """Whether ``result`` was written under a name other than the one it asked for,
    and not only because it followed a renamed directory (:func:`_directory_renames`).
    """
    return (
        result.requested_path is not None
        and result.path is not None
        and result.requested_path != result.path
        # An anti-item deletes; where it deleted is not a rename.
        and not result.member.is_anti
        and not _follows_renamed_dir(result.requested_path, result.path, renamed_dirs)
    )


def _error_suffix(result: ExtractionResult) -> str:
    """``": <detail>"`` for a blocked or failed member's line, or ``""`` with no error."""
    if result.error is None:
        return ""
    return f": {format_error_detail(result.error)}"


def _usage_line(report: ExtractionReport) -> str | None:
    """A dry run's closing account of how close the archive came to the reader limits.

    Read from the report's private resource-usage record, which exists to tune the
    limits: the largest decoder allocation archivey checked (xz, LZMA Alone and zstd
    leave theirs to their library), the key-derivation rounds' total, the spool peak and
    the last listing walk's totals. Each part appears only when it is not zero, and with
    no part there is no line; byte counts are exact, to compare with the limit fields.
    The listing's bytes are what its tracker holds at the end: a format's own totals
    held to ``max_metadata_bytes`` (ISO's UDF paths, CAB's block tables) and what a walk
    held only while it ran are not in it, so the label names the listing.
    """
    usage = report._resource_usage
    if usage is None:
        return None
    parts: list[str] = []
    if usage.decoder_memory:
        what = escape_member_name(usage.decoder_memory_what)
        parts.append(f"decoder memory {usage.decoder_memory} bytes ({what})")
    if usage.key_derivation_rounds:
        parts.append(f"{usage.key_derivation_rounds} key-derivation rounds")
    if usage.spool_bytes:
        parts.append(f"spool {usage.spool_bytes} bytes")
    if usage.listed_members or usage.listing_metadata_bytes:
        members = usage.listed_members
        parts.append(
            f"listing {members} member{'s' if members != 1 else ''}, "
            f"{usage.listing_metadata_bytes} bytes of listing metadata"
        )
    if not parts:
        return None
    return "peak use of the reader limits: " + "; ".join(parts)


def _escaped_where(result: ExtractionResult, target: Path, moves: Moves | None) -> str:
    """The destination to report for a member that did not keep it, terminal-safe.

    ``requested_path`` is built from the member's own name. STRICT refuses the controls
    0x01-0x1F and STANDARD writes them as ``%XX``, but other non-printable characters
    (DEL and the C1 controls under STANDARD, U+2028) pass through, and TRUSTED writes
    every name as stored. Printing it raw is the line-spoofing vector
    ``escape_member_name`` exists to close, so both the path and the name fallback go
    through it.

    Rendered relative to the extraction root first, matching ``name rewritten:``. That
    is not only for brevity: ``escape_member_name`` escapes backslashes, so handing it a
    native Windows path would double every separator (``C:\\Users\\...``). The relative
    name is ``/``-separated, so a backslash surviving into it is a real character in a
    member name — which is exactly what should be escaped."""
    if result.requested_path is not None:
        return escape_member_name(_relative_name(result.requested_path, target, moves))
    return escape_member_name(result.member.name)


def _relative_name(
    path: PurePath | None,
    target: PurePath,
    moves: Moves | None = None,
) -> str:
    """The on-disk name relative to the extraction root, for reporting.

    With ``moves``, a name the hoist moved out of ``target`` is given where the move put
    it, relative to ``target``'s parent (:meth:`Moves.place`). Falls back to the full
    path, still ``/``-separated, when the member landed outside ``target``, and to
    ``""`` when nothing was written."""
    if path is None:
        return ""
    try:
        relative = path.relative_to(target).as_posix()
    except ValueError:
        return path.as_posix()
    if moves is not None:
        return moves.place(relative)
    return relative


def _in_target(path: PurePath | None, target: PurePath) -> str | None:
    """``path`` relative to ``target``, ``/``-separated; ``None`` when nothing was
    written or the entry is not under ``target``, so no hoist moved it."""
    if path is None:
        return None
    try:
        return path.relative_to(target).as_posix()
    except ValueError:
        return None


def _hoist_renamed(
    path: PurePath | None, target: PurePath, moves: Moves | None
) -> bool:
    """Whether the hoist moved the entry at ``path`` itself to a new name. An entry
    inside a renamed directory only follows it, as in :func:`_follows_renamed_dir`.
    ``False`` when no hoist ran (``moves`` is ``None``) or nothing was written."""
    relative = _in_target(path, target)
    if relative is None or moves is None:
        return False
    return moves.names.get(relative, relative) != relative
