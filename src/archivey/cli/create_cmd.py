"""``create`` and ``convert`` verbs: write a new archive."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import os
import re
import shutil
import sys
from collections import Counter
from collections.abc import Callable, Generator
from decimal import Decimal
from typing import TYPE_CHECKING, Any, BinaryIO, NamedTuple, NoReturn, TextIO, cast

from archivey.cli.common import (
    has_signs_of_damage,
    open_for_cli,
    reject_empty_path,
    salvage_finds,
    write_whole,
)
from archivey.cli.errors import CliError
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.filters import MemberSelection, compile_patterns
from archivey.cli.format import escape_path, format_error_detail
from archivey.cli.password import CliPassword, resolve_password
from archivey.cli.progress import make_progress_callback
from archivey.cli.repair import RepairPlan, holds_file, plan_repair
from archivey.cli.unchecked import DamageNotes
from archivey.config import ArchiveyConfig
from archivey.diagnostics import Diagnostic, DiagnosticCode
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
)
from archivey.reader import ArchiveReader, ForwardArchiveReader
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


class _Chosen:
    """What a repair gave the writer, and what the writer refused of it, by name."""

    def __init__(self) -> None:
        self._files: Counter[str] = Counter()
        self._refused: Counter[str] = Counter()
        #: The members in the new archive.
        self.members = 0
        #: The files in it. Counted as they come, because each write to a held output
        #: asks, and an archive can hold any number of members.
        self.stored_files = 0

    def add(self, name: str, *, is_file: bool) -> None:
        self.members += 1
        if is_file:
            self._files[name] += 1
            self.stored_files += self._files[name] > self._refused[name]

    def refuse(self, name: str) -> None:
        self.members -= 1
        self._refused[name] += 1
        self.stored_files -= self._files[name] >= self._refused[name]


class _HeldOutput:
    """Standard output, a named pipe or a device for a repair: nothing goes there until
    a file is written.

    The writer can refuse a file that the plan keeps, such as one named ".". When it
    refuses them all, what was written of the new archive is thrown away. That is only
    folders and links, so it fits in memory."""

    def __init__(self, sink: BinaryIO, has_file: Callable[[], bool]) -> None:
        self._sink = sink
        self._has_file = has_file
        self._held: io.BytesIO | None = io.BytesIO()
        #: Where the archive begins in ``sink``, whose earlier bytes are not ours.
        self._start = sink.tell() if sink.seekable() else 0

    def write(self, data: bytes) -> int:
        if self._held is not None:
            self._held.write(data)
            # The writer writes nothing of a file that it refuses, so bytes that come
            # while a file is chosen and not refused mean that it goes in.
            if self._has_file():
                held, self._held = self._held.getvalue(), None
                write_whole(self._sink, held)
        else:
            write_whole(self._sink, data)
        return len(data)

    def seekable(self) -> bool:
        return self._sink.seekable()

    def tell(self) -> int:
        """Counted from the start of the archive, held or not."""
        if self._held is not None:
            return self._held.tell()
        return self._sink.tell() - self._start

    def seek(self, position: int) -> None:
        """A 7z goes back to its start, and then to its end again before more comes."""
        if self._held is not None:
            self._held.seek(position)
        else:
            self._sink.seek(self._start + position)

    def flush(self) -> None:
        self._sink.flush()

    def fileno(self) -> int:
        return self._sink.fileno()

    def isatty(self) -> bool:
        return self._sink.isatty()


def _is_undone(output: str) -> bool:
    """Whether nothing is left at ``output`` when the write fails, as at a path. What
    went to standard output, a named pipe or a device stays there."""
    return output != "-" and (os.path.isfile(output) or not os.path.exists(output))


def _is_special(output: str) -> bool:
    """Whether ``output`` is a named pipe or a device, such as ``/dev/stdout``."""
    return (
        output != "-"
        and os.path.exists(output)
        and not os.path.isfile(output)
        and not os.path.isdir(output)
    )


def _what_is_left(output: str) -> str:
    """What to tell the user of the new archive, when damage ended it."""
    if _is_undone(output):
        return "No archive was written"
    return "Throw away what was written, which is only part of an archive"


def _write(
    dest: str | BinaryIO,
    options: OutputOptions,
    config: ArchiveyConfig | None,
    fill: Callable[[ArchiveWriter], None],
    chosen: _Chosen | None = None,
) -> int:
    """Write one archive. Members left out for an error, or cut because the file grew,
    make the exit code 1; the library's log lines have named them. ``chosen`` is told
    of every member left out."""
    # Imported here, so that no other verb pays for it.
    from archivey.writing import create_archive

    failed = 0

    def count(diagnostic: Diagnostic) -> None:
        nonlocal failed
        if chosen is not None and diagnostic.code is DiagnosticCode.MEMBER_NOT_WRITTEN:
            chosen.refuse(str(diagnostic.context.to_dict()["member_name"]))
        # As in GNU tar, a file that grew makes the exit code 1 too.
        failed += diagnostic.code is DiagnosticCode.MEMBER_SOURCE_GREW or (
            diagnostic.code is DiagnosticCode.MEMBER_NOT_WRITTEN
            and bool(diagnostic.context.to_dict()["failed"])
        )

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


def _is_same_file(one: str, other: str) -> bool:
    try:
        return os.path.samefile(one, other)
    except (OSError, ValueError):
        # One does not exist, or is a URL.
        return False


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

    return _write(_destination(archive, options, sink), options, config, fill)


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


def _raise_for_damage(
    exc: CorruptionError,
    output: str,
    options: OutputOptions,
    reader: ForwardArchiveReader,
) -> NoReturn:
    """Raise ``exc``, which ended the new archive, with what the user can do."""
    if (
        options.stop_on_error
        or exc.member_name is None
        # The damage is in what all members share, so --exclude would only meet it
        # later.
        or isinstance(exc, TruncatedError)
        or reader.info.is_solid
    ):
        raise exc
    # Smaller members are left out. This one was already half written.
    raise CliError(
        f"{format_error_detail(exc)}. "
        f"The damage showed only after part of that member was written, so "
        f"it could not be left out. {_what_is_left(output)}. Pass --exclude to leave the "
        f"member out.",
        code=EXIT_FAIL,
    ) from exc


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
    keep_unchecked: bool = False,
    stdin: BinaryIO | None = None,
    track_io: bool = False,
    hide_progress: bool = False,
    config: ArchiveyConfig | None = None,
    err: TextIO | None = None,
) -> int:
    """Write the members of ``archive`` into a new archive of another format.

    With ``--salvage`` it repairs: it writes every member that can be read whole, and
    names the others. ``keep_unchecked`` also writes those that may have wrong contents.
    """
    _check_format(options, streams=False)
    salvages = config is not None and config.salvage is not None
    if keep_unchecked and not salvages:
        raise CliError("--keep-unchecked goes with --salvage", code=EXIT_USAGE)
    repairs = salvages and not options.stop_on_error
    if _is_single_stream(output, options):
        raise CliError(
            "the output would be a compressed file, which holds one file and no "
            "names. Name a .tar inside it, such as .tar.gz",
            code=EXIT_USAGE,
        )
    # Before the patterns are judged, whose answer depends on the archive.
    dest = _destination(output, options, sink)
    if repairs and options.format is None and _is_special(output):
        # The command opens these itself, and the library tells the format only from a
        # path.
        raise CliError(
            f"{quoted(output)} is a named pipe or a device, so --salvage needs "
            f"--format",
            code=EXIT_USAGE,
        )
    if repairs and _is_same_file(archive, output):
        # The library refuses this too, but only after the whole archive was read.
        raise CliError(
            "the command cannot replace an archive that is being salvaged: what "
            "salvage does not find would be lost. Write the new archive under another "
            "name.",
            code=EXIT_USAGE,
        )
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
    found, note_found = salvage_finds()
    bad_headers: set[int] = set()
    damage = DamageNotes()

    def note(diagnostic: Diagnostic) -> None:
        note_found(diagnostic)
        damage.note(diagnostic)
        member_id = diagnostic.context.member_id
        if (
            diagnostic.code is DiagnosticCode.MEMBER_HEADER_DAMAGED
            and member_id is not None
        ):
            bad_headers.add(member_id)

    with (
        open_for_cli(
            archive,
            stdin=stdin,
            password=resolve_password(password),
            track_io=track_io,
            config=config,
            err=err,
            progress=progress,
            on_diagnostic=note,
        ) as reader,
        contextlib.ExitStack() as opened,
    ):
        nothing_selected = "no member matches the patterns"
        indexed = None
        if selection.predicate is not None:
            indexed = reader.members_report_if_available()
        if indexed is not None:
            # Judged before the output is begun: standard output can't be taken back.
            selection.settle_from(indexed, err=err)
            if selection.settled and selection.selects_nothing:
                raise CliError(nothing_selected, code=EXIT_FAIL)

        nothing_left = "no file is left to write, so no archive was written"
        plan: RepairPlan | None = None
        chosen = _Chosen()

        def make_plan() -> RepairPlan:
            # --salvage is refused for what can be read only once.
            assert isinstance(reader, ArchiveReader)
            most = limits or (config or ArchiveyConfig()).extraction_limits
            made = plan_repair(
                reader,
                found,
                bad_headers,
                damage,
                selection=selection,
                most_bytes=most.max_extracted_bytes,
                keep_unchecked=keep_unchecked,
                err=err,
            )
            if not selection.settled and selection.report(err=err):
                raise CliError(nothing_selected, code=EXIT_FAIL)
            if made.nothing_left:
                raise CliError(nothing_left)
            return made

        if repairs and _is_special(output):
            # Opened here, because the library would write to it at once.
            # And before the plan, which can find nothing to write: whoever reads a named
            # pipe waits until it was opened and closed.
            dest = opened.enter_context(open(output, "wb"))
        if repairs and (output == "-" or _is_special(output)):
            # Before the output is begun, as above. At a path, a file that is in the way
            # is reported first.
            plan = make_plan()
            if not plan.is_clean:
                dest = cast(
                    BinaryIO, _HeldOutput(dest, lambda: chosen.stored_files > 0)
                )

        def fill(writer: ArchiveWriter) -> None:
            nonlocal plan
            if repairs and plan is None:
                plan = make_plan()

            def count(member: ArchiveMember) -> ArchiveMember:
                chosen.add(member.name, is_file=holds_file(member))
                return member

            try:
                writer.add_members(
                    reader,
                    selection.predicate if plan is None else plan.keeps,
                    filter=None if plan is None else count,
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
                # What ended the first pass ends this one too, after all its members.
                ended = None if plan is None else plan.error
                if ended is None or exc.member_name != ended.member_name:
                    _raise_for_damage(exc, output, options, reader)
            if plan is not None:
                if not plan.is_clean and not chosen.stored_files:
                    # The writer refused the last ones, such as a file named ".".
                    # Raised in the block, as below.
                    raise CliError(nothing_left)
            elif (
                salvages
                and options.stop_on_error
                and has_signs_of_damage(reader.diagnostics)
            ):
                # Nothing failed to read, as in a TAR cut after its last file.
                raise CliError(
                    f"the archive seems damaged or cut short. {_what_is_left(output)}."
                )
            elif not selection.settled and selection.report(err=err):
                # Raised in the block, so no archive with nothing in it is left.
                raise CliError(nothing_selected, code=EXIT_FAIL)
            listing = reader.members_report_if_available()
            members = () if listing is None else listing
            if reader.info.is_encrypted or any(m.is_encrypted for m in members):
                print("note: the source is encrypted. The new archive is not", file=err)

        code = _write(dest, options, config, fill, chosen)
        if plan is None:
            return code
        name = "standard output" if output == "-" else escape_path(output)
        print(f"{name}: {plan.summary(chosen.members)}", file=err)
        return code if plan.is_clean else EXIT_FAIL
