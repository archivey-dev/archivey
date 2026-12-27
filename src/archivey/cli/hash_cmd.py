"""``hash`` verb: checksums of the members' contents, as ``sha256sum`` prints them.

``main`` calls :func:`run_hash`. It reads every selected file in one pass and prints a
line for each, so that ``sha256sum -c`` can check a folder the archive was extracted to.
Three things follow from that use:

- A file whose data is damaged gets no line, only a ``FAIL`` line on stderr and exit 1.
  With ``--json`` it gets an object whose ``error`` says why.
- One path has one line. An older copy of a file, which extraction replaces, gets none.
  Where only the end of the archive tells which copy is current (a TAR, a pipe), the
  lines wait for it.
- A name in a file or a pipe is exact, but for the escapes ``sha256sum`` itself uses.
"""

from __future__ import annotations

import hashlib
import sys
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import BinaryIO, Protocol, TextIO

from archivey import ArchiveReader
from archivey.cli.common import (
    is_read_once,
    open_for_cli,
    salvage_finds,
    stdin_can_seek,
    write_whole,
)
from archivey.cli.errors import CliError
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.filters import MemberSelection
from archivey.cli.format import SalvageFind, escape_member_name, format_error_detail
from archivey.cli.json_output import error_record, member_record, write_json_line
from archivey.cli.logging_config import cli_opens_members
from archivey.cli.member_reads import (
    PassProgress,
    fault_types,
    indexed_totals,
    read_member,
    same_fault,
)
from archivey.cli.password import resolve_password
from archivey.cli.progress import ProgressCallback, make_progress_callback
from archivey.config import ArchiveyConfig, PasswordInput
from archivey.exceptions import (
    ArchiveyUsageError,
    LinkTargetNotFoundError,
    LinkTargetNotFoundReason,
)
from archivey.reader import ForwardArchiveReader
from archivey.types import ArchiveMember, MemberType

# --algorithm name -> what a --tag line calls it (as coreutils spells it, where it can).
ALGORITHMS = {
    "sha256": "SHA256",
    "sha1": "SHA1",
    "md5": "MD5",
    "sha224": "SHA224",
    "sha384": "SHA384",
    "sha512": "SHA512",
    "blake2b": "BLAKE2b",
    "crc32": "CRC32",
}


class _Hash(Protocol):
    def update(self, data: bytes, /) -> None: ...
    def hexdigest(self) -> str: ...


class _Crc32:
    """CRC-32 with the interface of a :mod:`hashlib` object."""

    def __init__(self) -> None:
        self._value = 0

    def update(self, data: bytes, /) -> None:
        self._value = zlib.crc32(data, self._value)

    def hexdigest(self) -> str:
        return f"{self._value:08x}"


def _new_hash(algorithm: str) -> _Hash:
    if algorithm == "crc32":
        return _Crc32()
    # Not a security decision here, and a FIPS build refuses MD5 and SHA-1 without it.
    return hashlib.new(algorithm, usedforsecurity=False)


@dataclass(frozen=True)
class _Failure:
    """Why a file has no checksums, as text. Rows are kept to the end of the run, and a
    kept exception would hold the read buffers that its traceback refers to."""

    detail: str
    record: Mapping[str, object]


@dataclass
class _Row:
    """One file: its checksums, or why reading it failed."""

    member: ArchiveMember
    digests: Mapping[str, str] | None = None
    failure: _Failure | None = None


@dataclass
class _Printer:
    """Prints the rows, to a file or a pipe as bytes and to a terminal as text."""

    out: TextIO
    # stdout's byte layer; ``None`` on a terminal, or when an in-process caller passed
    # a stream that holds text only.
    sink: BinaryIO | None
    tag: bool
    json_lines: bool
    found: Mapping[int, SalvageFind]

    def write_row(self, row: _Row) -> None:
        if self.json_lines:
            record = member_record(row.member, found=self.found)
            record["computed"] = None if row.digests is None else dict(row.digests)
            record["error"] = None if row.failure is None else row.failure.record
            write_json_line(record, self.out)
            return
        for algorithm, digest in (row.digests or {}).items():
            text = self._line(row.member.name, algorithm, digest)
            if self.sink is None:
                self.out.write(text)
            else:
                write_whole(self.sink, _encoded(text))

    def _line(self, name: str, algorithm: str, digest: str) -> str:
        """The line ``sha256sum`` prints, or ``sha256sum --tag``.

        A leading backslash says that the name is escaped: ``\\\\``, ``\\n`` and ``\\r``
        stand for a backslash, a line feed and a carriage return. On a terminal the
        other control characters are escaped too, so that a name cannot send it codes.
        """
        if name == "-":
            name = "./-"  # sha256sum -c would read its standard input
        escaped = name.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
        mark = "" if escaped == name else "\\"
        if self.sink is None:
            escaped = escape_member_name(name)
        if self.tag:
            return f"{mark}{ALGORITHMS[algorithm]} ({escaped}) = {digest}\n"
        return f"{mark}{digest}  {escaped}\n"


def _encoded(text: str) -> bytes:
    """``text`` in UTF-8, where a surrogate from ``surrogateescape`` is its byte again.

    Another lone surrogate (7z, RAR and Joliet names can hold one) has no such byte, and
    is written the way WTF-8 does.
    """
    try:
        return text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogatepass")


def run_hash(
    *,
    archive: str,
    patterns: list[str],
    exclude: list[str],
    exact: bool = False,
    algorithms: Sequence[str] = ("sha256",),
    tag: bool = False,
    json_lines: bool = False,
    verbose: bool,
    password: str | None,
    track_io: bool,
    hide_progress: bool = False,
    config: ArchiveyConfig | None = None,
    stdin: BinaryIO | None = None,
    sink: BinaryIO | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run ``archivey hash`` and return its exit code.

    ``sink`` is the byte layer of ``out``, or ``None`` to print text to ``out``, as on
    a terminal. ``archive`` ``-`` reads from ``stdin``.
    """
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    if archive == "-" and stdin is None:
        raise CliError("no standard input to read the archive from", code=EXIT_USAGE)
    pwd: PasswordInput = resolve_password(password)
    selection = MemberSelection(patterns, exclude, exact=exact)
    algorithms = list(dict.fromkeys(algorithms))
    on_progress = make_progress_callback(hide_progress=hide_progress, stream=err)
    if on_progress is not None:
        # Every stderr line clears the status line and the bar first, and so does every
        # stdout line that goes to the same terminal.
        err = on_progress.guard(err)
        out = on_progress.guard_output(out)
    found, note_found = salvage_finds()
    printer = _Printer(
        out,
        sink,
        # Two plain lines for one file would not say which checksum is which.
        tag=tag or len(algorithms) > 1,
        json_lines=json_lines,
        found=found,
    )
    with open_for_cli(
        archive,
        password=pwd,
        track_io=track_io,
        config=config,
        stdin=stdin,
        err=err,
        progress=on_progress,
        on_diagnostic=note_found,
        reopens=True,
    ) as reader:
        indexed = reader.members_report_if_available()
        progress = PassProgress(members_total=None, total_bytes=None)
        if indexed is not None:
            # Judge the patterns before printing anything when the index is free.
            selected = selection.settle_from(indexed, err=err)
            if selection.settled and selection.selects_nothing:
                return EXIT_FAIL
            progress.members_total, progress.total_bytes = indexed_totals(selected)
        run = _HashRun(
            reader,
            algorithms,
            progress=progress,
            on_progress=on_progress,
            # A complete index has already said which copy of a path is current.
            printer=printer if selection.settled else None,
            verbose=verbose,
            err=err,
        )
        try:
            run.read(selection)
        finally:
            if on_progress is not None:
                on_progress.close()
        if archive == "-":
            assert stdin is not None
            can_reopen = stdin_can_seek(stdin)
        else:
            can_reopen = not is_read_once(archive)
        run.read_links(can_reopen=can_reopen)
        if not run.ended_early and not selection.settled:
            listed = reader.members_report_if_available()
            if listed is not None and listed.error is None:
                # Judged again on what the archive lists: the directory at the end of a
                # ZIP read from a pipe can leave out, rename or retype what the pass
                # saw.
                selection = MemberSelection(patterns, exclude, exact=exact)
                run.settle(selection.settle_from(listed, err=err))
                run.failed |= selection.selects_nothing
            else:
                run.failed |= selection.report(err=err)
        for row in run.waiting():
            printer.write_row(row)
    return EXIT_FAIL if run.failed else EXIT_OK


def _failure(exc: BaseException) -> _Failure:
    return _Failure(format_error_detail(exc), error_record(exc))


def _file_of(member: ArchiveMember) -> ArchiveMember:
    """The member whose data ``member`` has: for a hard link, the file at the end of
    its chain, or a hard link where the chain reaches no file."""
    seen = {member.member_id}
    while member.type is MemberType.HARDLINK:
        target = member.link_target_member
        if target is None or target.member_id in seen:
            break
        member = target
        seen.add(member.member_id)
    return member


@dataclass
class _HashRun:
    """One pass over the archive, and what it found."""

    reader: ForwardArchiveReader
    algorithms: Sequence[str]
    progress: PassProgress
    on_progress: ProgressCallback | None
    # Prints a row as soon as it is known; ``None`` while no one can say yet whether a
    # later copy replaces it.
    printer: _Printer | None
    verbose: bool
    err: TextIO
    failed: bool = False
    # The pass raised, so members after that were never offered.
    ended_early: bool = False
    # The rows not printed yet, in archive order, and the hard links whose target the
    # pass did not read, which are among them.
    _rows: list[_Row] = field(default_factory=list)
    _links: list[_Row] = field(default_factory=list)
    # What reading each file gave, by member id, for the hard links to it. A file is
    # read once however many links it has, also when that read failed.
    _results: dict[int, _Row] = field(default_factory=dict)
    # The names that are a symlink at this point of the archive, and the ids of the
    # hard links to one: extraction makes those symlinks too.
    _symlinks: set[str] = field(default_factory=set)
    _links_to_symlinks: set[int] = field(default_factory=set)

    def _offer(self, selection: MemberSelection, member: ArchiveMember) -> bool:
        """``selection`` as the pass's predicate. It is offered every member in archive
        order, so it is also where the symlinks are noted, selected or not.

        ``link_target_member`` can't tell: it is the file at the end of the links, which
        a later member can replace while the symlink stays.
        """
        if member.type is MemberType.HARDLINK and member.link_target in self._symlinks:
            self._links_to_symlinks.add(member.member_id)
            self._symlinks.add(member.name)
        elif member.type is MemberType.SYMLINK:
            self._symlinks.add(member.name)
        else:
            # A directory's name ends in "/", and a hard link to "s" can mean "s/".
            self._symlinks.discard(member.name.removesuffix("/"))
        return selection(member)

    def read(self, selection: MemberSelection) -> None:
        """Hash the selected files in one pass.

        As in ``test``: a member's fault is raised by its own read and the pass goes
        on, while damage to the archive's structure ends the pass.
        """
        member_error: BaseException | None = None
        with self.reader.stream_members(
            lambda member: self._offer(selection, member)
        ) as members:
            while True:
                try:
                    member, stream = next(members)
                except StopIteration:
                    return
                except BrokenPipeError:
                    raise
                except fault_types() as exc:
                    self.failed = self.ended_early = True
                    # The same fault as the member's that was just reported gets no
                    # second line.
                    if member_error is None or not same_fault(exc, member_error):
                        print(f"archivey: {format_error_detail(exc)}", file=self.err)
                    print("hash stopped; later members were not read", file=self.err)
                    return
                member_error = None
                is_link = member.type is MemberType.HARDLINK
                if is_link and member.member_id not in self._links_to_symlinks:
                    self._add_link(member)
                elif stream is None or not member.is_file:
                    if self.verbose:
                        print(f"skip {escape_member_name(member.name)}", file=self.err)
                else:
                    row = _Row(member)
                    member_error = self._hash(row, stream)
                    self.progress.files_done += 1
                    if self.on_progress is not None and member_error is None:
                        self.on_progress(self.progress.event(member, member.size or 0))
                    self._add(row)

    def _hash(self, row: _Row, stream: BinaryIO) -> BaseException | None:
        """Read ``stream`` to its end, which also makes the reader check the member's
        own digest, and fill ``row``. A failure is reported here, and returned."""
        hashes = {algorithm: _new_hash(algorithm) for algorithm in self.algorithms}

        def update(data: bytes) -> None:
            for each in hashes.values():
                each.update(data)

        self._results[_file_of(row.member).member_id] = row
        try:
            read_member(stream, row.member, self.progress, self.on_progress, update)
        except BrokenPipeError:
            raise
        except fault_types() as exc:
            self._fail(row, _failure(exc))
            return exc
        row.digests = {name: each.hexdigest() for name, each in hashes.items()}
        return None

    def _fail(self, row: _Row, failure: _Failure) -> None:
        self.failed = True
        row.failure = failure
        name = escape_member_name(row.member.name)
        print(f"FAIL {name}: {failure.detail}", file=self.err)

    def _add(self, row: _Row) -> None:
        if self.printer is None:
            self._rows.append(row)
        elif row.member.is_current:
            self.printer.write_row(row)

    def _add_link(self, member: ArchiveMember) -> None:
        """A hard link is the file it names, so it has that file's checksums. The pass
        has read the file already, unless the patterns left it out."""
        row = _Row(member)
        if self._take_result(row):
            self._add(row)
        else:
            self._links.append(row)
            self._rows.append(row)

    def _take_result(self, link: _Row) -> bool:
        """Give ``link`` what reading its file gave, if that was read."""
        result = self._results.get(_file_of(link.member).member_id)
        if result is None:
            return False
        link.digests = result.digests
        if result.failure is not None:
            self._fail(link, result.failure)
        return True

    def read_links(self, *, can_reopen: bool) -> None:
        """Hash the files that the pass did not read and a hard link needs."""
        for row in self._links:
            if self._take_result(row):
                continue
            linked = _file_of(row.member)
            if not linked.is_file and linked.type is not MemberType.HARDLINK:
                kind = "a directory" if linked.is_dir else "not a file"
                # format_error_detail() escapes the name.
                detail = f"the hard link points to {linked.name}, {kind}"
                self._fail(row, _failure(CliError(detail)))
            elif can_reopen:
                self._reopen(row)
            elif not self.ended_early and linked.type is MemberType.HARDLINK:
                # What open() raises, but it can say which link of a chain is the broken
                # one: a pass leaves the target of every link in such a chain unset.
                self._fail(
                    row,
                    _failure(
                        LinkTargetNotFoundError(
                            "The hard link leads to no file in the archive",
                            reason=LinkTargetNotFoundReason.UNRESOLVED,
                            member_name=row.member.name,
                            link_target=row.member.link_target,
                        )
                    ),
                )
            else:
                self._fail(
                    row,
                    _failure(
                        CliError(
                            "the file this hard link points to was not read, and it "
                            "can't be read again from a pipe"
                        )
                    ),
                )

    def _reopen(self, row: _Row) -> None:
        assert isinstance(self.reader, ArchiveReader)
        try:
            with cli_opens_members():
                stream = self.reader.open(row.member)
        except BrokenPipeError:
            raise
        except (ArchiveyUsageError, *fault_types()) as exc:
            self._fail(row, _failure(exc))
            self._results[_file_of(row.member).member_id] = row
            return
        self._hash(row, stream)

    def settle(self, selected: Sequence[ArchiveMember]) -> None:
        """Hold the rows to ``selected``, what the patterns select in the finished
        listing: no row for anything else, and a failure for a file without one."""
        read = {row.member.member_id: row for row in self._rows}
        rows: list[_Row] = []
        for member in selected:
            row = read.get(member.member_id)
            is_link = member.type is MemberType.HARDLINK
            if is_link and member.member_id in self._links_to_symlinks:
                continue
            if not (member.is_file or is_link):
                if row is not None and self.verbose:
                    # The pass took it for a file, so it has not said this yet.
                    print(f"skip {escape_member_name(member.name)}", file=self.err)
                continue
            if row is None:
                if not member.is_current:
                    continue
                row = _Row(member)
                self._fail(
                    row,
                    _failure(
                        CliError(
                            "the archive gives this file another name or type at its "
                            "end, after the pipe had passed its data; hash it from a "
                            "file instead"
                        )
                    ),
                )
            rows.append(row)
        self._rows = sorted(rows, key=lambda row: row.member.member_id)

    def waiting(self) -> list[_Row]:
        """The rows not printed yet, without those that a later copy replaces and those
        that the finished listing leaves out: a ZIP read from a pipe can hold a file
        that its directory, at the end, does not list."""
        rows = [row for row in self._rows if row.member.is_current]
        report = self.reader.members_report_if_available()
        if report is not None:
            listed = {member.member_id for member in report.members}
            rows = [row for row in rows if row.member.member_id in listed]
        if self.ended_early:
            # A listing that stopped half-way has not said which copies are current.
            rows = list({row.member.name: row for row in rows}.values())
        return rows
