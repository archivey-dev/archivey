"""Public entry points: open archives and query format support.

:func:`open_archive` and :func:`open_pipe` run these steps in order. The order matters:
each refusal comes before the steps whose message would mislead the caller (for example,
a format that cannot be read from a pipe is refused before the caller is told to install
its package).

1. Check the arguments: a wrong-typed or ``UNKNOWN`` ``format=``, a bad config or
   encoding, ``streaming=True`` or a pipe with ``concurrent_operations=True``
   or with a config that turns salvage on (the caller's, or the ``parent=`` reader's).
2. Resolve the source (``resolve_source``): a path, a
   stream, or a list of volumes becomes one ``ArchiveSource``. Under ``open_pipe()`` a
   source that can seek is then read as a pipe (``ArchiveSource.read_as_pipe``), and a
   directory is refused.
3. Decide the format (``_decide_format``): refuse a lone numbered volume
   (``.7z.NNN`` / ``.zip.NNN`` / ``.exe.NNN``, then Info-ZIP ``.zNN``), unless
   ``format=`` names a format other than the one the parts join into (ZIP or 7z; ZIP
   for ``.zNN``) or volume discovery is off for the numbered parts; then take the
   directory, ``format=``, or detection. A stub-only ``.exe`` / ``.sfx`` with no archive magic
   is followed to the split first volume beside it.
4. Refuse a format this open can never read (``_refuse_unopenable_format``): off
   by policy, out of a replacement plugin's reach, a volume set for a format without
   volumes, a raw CD sector image, or a recognised-only format (none is built in).
5. Pick the backend (``_backend_for_source``): refuse a non-seekable source for a
   format that needs to seek in either mode, look up the backend
   (``PackageNotInstalledError``), emit the ``password=`` diagnostic, and
   refuse a non-seekable source outside ``open_pipe()``.
6. Open: rebase the source, then ``backend.open_read(...)`` over the payload region
   that detection found.

:func:`open_stream` is the smaller counterpart for one compressed stream with no
archive container.
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import warnings
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, NoReturn, cast, overload

# ``ArchiveyConfig`` and ``FormatInfo`` are imported ``X as X``: this module's signatures
# name them, so they stay bound here, and the alias tells a type checker
# that ``from archivey.core import ArchiveyConfig`` still works.
from archivey.config import (
    DEFAULT_ARCHIVEY_CONFIG as _DEFAULT_CONFIG,
    ArchiveyConfig as ArchiveyConfig,  # noqa: PLC0414
    PasswordInput,
)
from archivey.detection import FormatInfo as FormatInfo  # noqa: PLC0414
from archivey.diagnostics import DiagnosticCode, OnDiagnostic
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    FormatDetectionError,
    SourceChangedError,
    StreamNotSeekableError,
    TruncatedError,
    UnsupportedFeatureError,
    _set_message,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.arg_checks import (
    check_bool,
    check_callable,
    check_config,
    check_count,
    check_instance,
    check_path_not_empty,
    raise_if_text_stream,
    raise_if_write_only_stream,
    refuse_url_string,
)
from archivey.internal.backends.zip.detect import (
    ZIP_LONE_PART_MSG,
    is_zip_split_segment_name,
)
from archivey.internal.caller_stop import archivey_error_in, public_boundary
from archivey.internal.config import stream_config_from_archivey
from archivey.internal.config_copy import config_with_callbacks
from archivey.internal.detection import (
    detect_format,
    detect_format_into,
    directory_format_info,
    probe_config,
)
from archivey.internal.diagnostic_contexts import UnusedArgumentContext
from archivey.internal.diagnostics_collector import collector_from_config
from archivey.internal.format_adapter import replacement_name
from archivey.internal.format_args import (
    coerce_archive_format,
    coerce_stream_or_archive_format,
    outer_stream_format,
)
from archivey.internal.format_provenance import FormatProvenance, stamp_error_context
from archivey.internal.format_table import (
    handler_entry,
    load as load_entry_path,
    script_signatures,
)
from archivey.internal.nesting import joining
from archivey.internal.open_site import OpenSite, capture_open_site
from archivey.internal.overrides import override
from archivey.internal.password import _PasswordCandidates
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.pipe_copy import copy_to_temporary_file
from archivey.internal.read_progress import LOCAL_REPORT_STEP
from archivey.internal.registry import (
    format_availability,
    get_registry,
    list_known_formats,
    list_known_libraries,
    list_supported_formats,
)
from archivey.internal.remote import (
    emit_source_change_undetectable,
    is_open_file,
    noting_fsspec_decoding,
    raising_source_change,
    refuse_compressed_open_file_stream,
)
from archivey.internal.salvage import requesting_salvage
from archivey.internal.sfx import read_payload_end
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs import (
    codec_for_stream_format,
    open_codec_stream,
)
from archivey.internal.streams.codecs.base import put_back
from archivey.internal.streams.streamtools import (
    OneReadEachStream,
    is_stream,
    source_name,
)
from archivey.internal.volumes import (
    OpenSourceInput,
    ReportReads,
    ResolvedSource,
    SourceItem,
    first_volume_for_stub,
    incomplete_lone_byte_slice_error,
    is_sfx_stub_name,
    is_source_sequence,
    resolve_source,
)
from archivey.internal.warning_site import caller_stacklevel
from archivey.reader import ArchiveReader, ArchiveStream, ForwardArchiveReader
from archivey.terminal import display_path
from archivey.types import (
    ArchiveFormat,
    ContainerFormat,
    MemberStreams,
    OnSourceRead,
    StreamFormat,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from archivey.config import DecoderLimits
    from archivey.internal.base_reader import BaseArchiveReader, ReadBackend
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

__all__ = [
    "detect_format",
    "format_availability",
    "list_known_formats",
    "list_known_libraries",
    "list_supported_formats",
    "open_archive",
    "open_stream",
]


def _forced_payload_end(
    archive_source: ArchiveSource, backend_cls: type[ReadBackend]
) -> int | None:
    """Where a signed executable's certificate table starts, for an open that has no
    executable judgement from detection: a forced ``format=``, or a format detection
    guessed from the name; ``None`` when nothing ends the region early.

    Read from the source's first :data:`~archivey.internal.sfx.LAYOUT_PREFIX` bytes
    with the function detection uses, so the open sees the end auto-detection
    reports. Only for a backend that can carry a stub (``SFX_MAGIC``); the others
    refuse an end. Not for a source that cannot seek, whose size is unknown and whose
    table therefore cannot be placed (detection gives none there either). A volume
    set is read as its joined bytes, as detection reads it: the last part's table
    ends the join.
    """
    if not backend_cls.SFX_MAGIC or not archive_source.seekable():
        return None
    return read_payload_end(archive_source, archive_source.size)


def _program_resources(
    archive_source: ArchiveSource, backend_cls: type[ReadBackend]
) -> ProgramResources | None:
    """The resources of a PE program at the start of the source, for a backend that
    can carry a stub (``SFX_MAGIC``) on a seekable source of known size.

    Built for detected and forced opens alike, so an archive stored as a program
    resource gets the same trailing-data answer either way. Reads nothing here: the
    backend's trailing-data check reads the headers when it found a non-zero byte.
    """
    if not backend_cls.SFX_MAGIC or not archive_source.seekable():
        return None
    size = archive_source.size
    if size is None:
        return None
    return ProgramResources(archive_source, size)


def _name_script_archive(
    exc: ArchiveyError, archive_source: ArchiveSource, format: ArchiveFormat
) -> None:
    """Say so in ``exc`` when a forced ``format=`` failed on an archive that starts with
    a script of its own format (makeself).

    A makeself ``.run`` holds compressed TARs behind its shell header, so
    ``format=TAR_GZ`` fails at byte 0 and does not look for them: the same file must
    not list one way when its format is named and another when detected. The error
    names the format that reads it instead. Only a source that can seek is looked
    at again; a stream's first bytes are gone. The caller's own exception, raised
    out of a diagnostic's delivery or a read callback, is left as raised.
    """
    if (
        not isinstance(exc, CorruptionError)
        or from_source_callback(exc)
        or not archive_source.seekable()
    ):
        return
    scripts = script_signatures()
    try:
        position = archive_source.tell()
        archive_source.seek(0)
        head = archive_source.read(max(map(len, scripts), default=0))
        archive_source.seek(position)
    except (OSError, ValueError):
        return
    found = next(
        (fmt for magic, fmt in scripts.items() if head.startswith(magic)), None
    )
    if found is None or found.container == format.container:
        return
    name = found.container.value
    message = (
        f"{exc.raw_message.rstrip('.')}. The file is a {name} archive: open it with "
        f'format="{name}", or with no format=, to read the files behind its script'
    )
    _set_message(exc, message)


def _format_provenance(
    source_path: Path | None,
    requested_format: ArchiveFormat | None,
    detected: FormatInfo | None,
    *,
    is_directory: bool = False,
) -> FormatProvenance:
    """Record where the resolved format came from, for the empty-listing check.

    ``detected is None`` means detection never ran: either the caller asserted a format,
    or the source is a directory path (which resolves to ``DIRECTORY`` before detection).
    A directory path is ``"directory"`` even with ``format=DIRECTORY`` passed: the
    filesystem decided it, and any other ``format=`` is refused before this point.
    The re-detection source is kept only for the asserted case, and only when the
    opened source is one file (``source_path``) — reopening a file cannot disturb the
    reader, while seeking a live stream back to its origin can. It is the source as
    resolution left it, not the caller's argument: a later RAR part, a followed stub
    and a joined set all open something other than the name the caller passed, and
    re-detecting that name would judge a different file.
    """
    if detected is not None:
        chosen_by = "extension" if detected.detected_by == "extension" else "content"
        # Provenance, not confidence: stamp when a probe was the sole evidence.
        probe_only = (
            detected.detected_by == "content_probe" and not detected.corroborated
        )
        return FormatProvenance(
            chosen_by=chosen_by,
            probe_only=probe_only,
            compressor_confirmed=detected._compressor_confirmed,
        )
    if requested_format is None or is_directory:
        return FormatProvenance(chosen_by="directory")
    return FormatProvenance(chosen_by="argument", source=source_path)


def _refuse_unjoined_volume_names(
    resolved: ResolvedSource,
    format: ArchiveFormat | None,
    archive_name: str | None,
    *,
    discover_volumes: bool = True,
) -> None:
    """Refuse a single source whose name says it is one part of a split set.

    A middle or last part usually has no magic at offset 0, so detection would give a
    misleading answer; the name gives a clear one. A joined set (more than one volume)
    passes.
    """
    # A folder is never a part, whatever its name (``backup.part2``, ``a.z01``).
    if resolved.volume_count != 1 or resolved.source.is_directory:
        return
    # Numbered parts are joined for ZIP and 7z. An explicit other format=
    # must be honoured or refused as a format conflict, not rewritten as a
    # missing-volume error. With discovery off nothing looked for the other parts,
    # so the part is read as the one file it is, and its reader says what it finds.
    # A lone ``OpenFile`` is never searched, but with discovery on its name is read
    # as a local part's is: refused as a part, with the message naming the list.
    # A split part (``x.tar.gz.part01``) can be a part of any format, so any explicit
    # ``format=`` is honoured for it.
    if discover_volumes:
        error = incomplete_lone_byte_slice_error(
            archive_name,
            remote=resolved.source.is_lone_remote,
            numbered=format is None
            or format in (ArchiveFormat.ZIP, ArchiveFormat.SEVEN_Z),
            split=format is None,
        )
        if error is not None:
            raise error
    # An Info-ZIP ``.zNN`` part not joined: the ``.zip`` that ends its set is not
    # beside it, or discovery is off. A middle part has no magic at offset 0, so the
    # name answers here. A later ``.zip.NNN`` part with discovery off is refused the same
    # way; a first ``.zip.001`` is read as the start of the ZIP.
    if is_zip_split_segment_name(archive_name) and (
        format is None or format == ArchiveFormat.ZIP
    ):
        raise TruncatedError(
            ZIP_LONE_PART_MSG,
            archive_name=archive_name,
            source_format=ArchiveFormat.ZIP,
        )


def _follow_stub_volume(
    slot: _SourceSlot, format: ArchiveFormat | None, config: ArchiveyConfig | None
) -> ResolvedSource | None:
    """Switch ``slot`` from a stub-only ``.exe`` / ``.sfx`` to the split set beside it.

    Returns the resolved first volume, or ``None`` when no split volume sits beside
    the stub (``slot`` is then unchanged). Raises :class:`ArchiveyUsageError` when
    ``format`` names a different container than the volume's, :class:`OpenError` when
    the volume found is a symbolic link, and the volume-name refusals of
    :func:`_refuse_unjoined_volume_names`.
    """
    stub = slot.current.path
    if stub is None or (config is not None and not config.discover_volumes):
        return None
    alt = first_volume_for_stub(stub)
    if alt is None:
        return None
    reporter = slot.current.reporter
    resolved = resolve_source(
        alt,
        report=None
        if reporter is None
        else ReportReads(reporter.callback, reporter.step, reporter.nest_level),
    )
    try:
        # The split set is the archive's file now: it reports as the stub did.
        resolved.source.report_reads_like(slot.current, after=resolved.reported)
        if format is not None:
            try:
                info = detect_format(
                    resolved.source,
                    config=probe_config(config),
                    follow_stub_volumes=False,
                )
            except FormatDetectionError as exc:
                if from_source_callback(exc):
                    raise
                # This probe only catches a confident container mismatch. A volume
                # it cannot identify proves no conflict; the real detection after the
                # switch reports it, to the caller's own collector.
            else:
                if info.format.container != format.container:
                    # DR-15's value half: format= is a usable type, and the call
                    # refuses this value because it conflicts with what the source is.
                    raise _UsageValueError(
                        f"{display_path(stub)} has no archive magic; the split first "
                        f"volume beside it is {info.format.display_name}, but "
                        f"format={format!r} was requested."
                    )
        _refuse_unjoined_volume_names(resolved, format, resolved.archive_name)
    except BaseException:
        resolved.source.close()
        raise
    slot.replace(resolved.source)
    return resolved


# Three overloads carry the access mode into the return type: the default
# ``streaming=False, pipe=False`` gives the full ``ArchiveReader``, while
# ``streaming=True``, ``pipe=True`` or a flag known only at run time gives
# ``ForwardArchiveReader``, which lacks the random-access methods, so a type checker
# flags a call that would raise.
@overload
def open_archive(
    source: OpenSourceInput,
    *,
    format: ArchiveFormat | str | None = None,
    streaming: Literal[False] = False,
    pipe: Literal[False] = ...,
    seekable_members: bool = False,
    concurrent_operations: bool = False,
    password: PasswordInput = None,
    config: ArchiveyConfig | None = None,
    on_diagnostic: OnDiagnostic | None = None,
    on_source_read: OnSourceRead | None = None,
    source_read_step: int | None = None,
    parent: ForwardArchiveReader | None = None,
) -> ArchiveReader: ...


@overload
def open_archive(
    source: OpenSourceInput,
    *,
    format: ArchiveFormat | str | None = None,
    streaming: bool,
    pipe: bool = ...,
    seekable_members: bool = False,
    concurrent_operations: bool = False,
    password: PasswordInput = None,
    config: ArchiveyConfig | None = None,
    on_diagnostic: OnDiagnostic | None = None,
    on_source_read: OnSourceRead | None = None,
    source_read_step: int | None = None,
    parent: ForwardArchiveReader | None = None,
) -> ForwardArchiveReader: ...


@overload
def open_archive(
    source: OpenSourceInput,
    *,
    format: ArchiveFormat | str | None = None,
    streaming: bool = False,
    pipe: bool,
    seekable_members: bool = False,
    concurrent_operations: bool = False,
    password: PasswordInput = None,
    config: ArchiveyConfig | None = None,
    on_diagnostic: OnDiagnostic | None = None,
    on_source_read: OnSourceRead | None = None,
    source_read_step: int | None = None,
    parent: ForwardArchiveReader | None = None,
) -> ForwardArchiveReader: ...


class _LeftOut:
    """What the deprecated ``pipe=`` holds when the caller left it out, so that ``None``
    is refused as the wrong type it is. ``help(open_archive)`` shows its repr."""

    @override
    def __repr__(self) -> str:
        return "<left out>"


_LEFT_OUT: Any = _LeftOut()


@public_boundary
def open_archive(
    source: OpenSourceInput,
    *,
    format: ArchiveFormat | str | None = None,
    streaming: bool = False,
    pipe: bool = _LEFT_OUT,
    seekable_members: bool = False,
    concurrent_operations: bool = False,
    password: PasswordInput = None,
    config: ArchiveyConfig | None = None,
    on_diagnostic: OnDiagnostic | None = None,
    on_source_read: OnSourceRead | None = None,
    source_read_step: int | None = None,
    parent: ForwardArchiveReader | None = None,
) -> ForwardArchiveReader:
    """Open an archive for reading.

    ``source`` is a path, a directory (opened as a pseudo-archive of its files), a
    binary file object, an ``fsspec.core.OpenFile``, or an ordered sequence of paths,
    streams or ``OpenFile`` objects that together form a multi-volume archive. A ``str``
    is always a local path, never a URL. A file object is read from its current
    position, which counts as offset 0, and must be blocking: a non-blocking one that
    has nothing ready raises ``BlockingIOError``. The user docs ("What you can open",
    "Remote archives") cover volume discovery and how an ``OpenFile`` is read.

    The format is detected from the content, then the name, unless ``format=`` names
    it.

    **Access mode.** ``streaming=False`` (the default) opens for random access and
    returns an :class:`~archivey.ArchiveReader`. ``streaming=True`` promises one forward
    pass and returns a :class:`~archivey.ForwardArchiveReader`, which lacks
    ``members()``, ``get()``, ``open()`` and ``read()``. A ``streaming`` value known
    only at run time is annotated the same way; every reader is an ``ArchiveReader`` at
    run time, so the difference is in the annotations only. Both modes need a source
    that can seek, and give the same members, metadata and errors. A source that cannot
    seek (a pipe, a socket, an HTTP response) raises ``StreamNotSeekableError``: open it
    with :func:`~archivey.open_pipe`. ``pipe=True`` does what ``open_pipe()`` does. It
    is deprecated since 0.8.0, warns, and goes in 0.9.0.

    **Opt-ins.** By default a member stream is forward-only, one may be open at a time,
    and reader calls do not overlap.

    - ``seekable_members=True``: ``seek()`` works on a stream from ``open()``;
      without it ``seek()`` raises ``io.UnsupportedOperation``. A backward seek may
      decompress again from the start. After the first such seek, a stream over a
      compressed or encrypted member keeps what it decodes, in memory and then in a
      temporary file, so seeking back again reads the kept bytes
      (``SpoolLimits.max_seek_bytes``); so does a member of a compressed TAR, whose
      seek back decodes the archive stream again. A ``stream_members()`` stream
      never seeks.
    - ``concurrent_operations=True``: any number of member streams may be open, and
      ``open()``, ``read()``, ``get()``, ``members()``, ``members_report()`` and
      iteration may run from several threads at once. Each member stream belongs to
      one thread at a time. It does not make a solid archive cheaper to read out of
      order. Without it, a second ``open()`` while a stream is open raises
      ``ArchiveyUsageError``.

    In both modes ``stream_members()``, ``extract_all()`` and ``verify_all()`` have the
    reader to themselves: any other reading call during a pass raises
    ``ArchiveyUsageError``, and a pass raises when it starts if another call is running
    or a stream from ``open()`` is still open. ``format``, ``info``, ``cost``,
    ``diagnostics``, ``member in reader`` and ``members_report_if_available()`` stay
    readable beside a pass. ``close()`` never waits for another thread: a running call
    raises ``ArchiveyUsageError`` at its next check, and the archive is released when
    the last call returns. The user docs ("Several members at once") give the full
    rules.

    **Settings.** ``config`` holds how archivey handles the archive: limits, policies,
    accelerators and encodings. ``None`` uses
    :data:`~archivey.config.DEFAULT_ARCHIVEY_CONFIG`. One config can serve every call.

    **Callbacks.** ``on_diagnostic`` is called with each diagnostic the policy collects
    or raises, detection's included. ``on_source_read`` is called with a
    :class:`~archivey.types.SourceProgress` as archivey reads the archive's own file:
    about once per ``source_read_step`` bytes (1 MiB by default; ``0`` reports every
    read) for a local source, and around each range request for an ``OpenFile``. Both
    run on the thread whose call needs them. An exception raised in ``on_source_read``
    propagates out of that read and out of every later read of the file. A reader
    opened with ``parent=`` that names neither callback uses its parent's, and its
    ``SourceProgress.nest_level`` is one more. The user docs ("Showing progress")
    cover what is and isn't reported.

    ``password`` is one password, an ordered sequence of candidates (most likely
    first, since each wrong one costs a key derivation), or a provider callable called
    when a password is needed. A concrete password given for a format with no
    encryption, such as TAR, is ignored and recorded as ``PASSWORD_ARGUMENT_UNUSED``.

    ``parent`` is the reader this archive was found in. The new reader keeps its own
    limits and joins its parent's nest, which is also held to three totals from the
    outermost reader's config: ``ListingLimits.max_members``,
    ``DecoderLimits.max_ratio`` times the outermost archive's size, and
    ``DecoderLimits.max_nest_decoded_bytes``. A child's config can tighten those totals,
    never loosen them; with no ``config`` the child uses its parent's. A chain holds at
    most nine archives; opening a tenth raises
    :exc:`~archivey.exceptions.UnsupportedFeatureError`. The child does not take
    ``seekable_members`` from its parent: to open a member of the child as an archive
    too, pass ``seekable_members=True`` at that level again. Keep each member stream
    open while the reader opened from it is in use.
    :meth:`ArchiveReader.open_nested() <archivey.ArchiveReader.open_nested>` does all
    of this for a member: it needs no ``seekable_members`` at any level and owns the
    member stream.

    ``ArchiveyConfig(salvage=SalvageLimits())`` reads past damage that ends the
    default listing (salvage mode, see ``ArchiveyConfig.salvage``). It needs a
    seekable source.

    Reader calls made after the open raise the same ``ReadError`` subclasses for damage,
    a wrong password or a missing link target that shows only when a member is read.

    Raises:
        FormatDetectionError: No format matches the source's contents or name.
        StreamNotSeekableError: The source cannot seek.
        CorruptionError: The archive's header is damaged or cut short. A numbered split
            set with a missing part raises the subclass
            :class:`~archivey.TruncatedError`.
        EncryptionError: The member list is encrypted (7z, RAR) and no password given
            opens it.
        UnsupportedFeatureError: The format is recognized, but this archive uses a
            variant or feature archivey cannot read, or ``config.formats`` does not
            allow the format.
        PackageNotInstalledError: The format needs an optional package that is not
            installed, such as a plugin's own package.
        ResourceLimitError: The archive exceeds a limit that is checked at open, such as
            :class:`~archivey.config.ListingLimits` ``max_members`` while a ZIP, 7z, RAR or ISO
            index is parsed, or :class:`~archivey.config.DecoderLimits` for data the open
            decodes.
        DiagnosticRaisedError: A diagnostic that the :class:`~archivey.DiagnosticPolicy`
            in the config raises on, recorded while the archive is detected or opened.
        ArchiveyUsageError: One argument has a type or value the call cannot use (then
            also a ``TypeError`` or ``ValueError``), or ``streaming=True`` is combined
            with ``concurrent_operations=True`` or with a config that turns salvage on
            (the ``parent=`` reader's when no ``config=`` is given).
        FileNotFoundError: The path does not exist. Other ``OSError`` from reading the
            source is not wrapped either.
    """
    if pipe is _LEFT_OUT:
        pipe = False
    else:
        check_bool(pipe, call="open_archive(pipe=…)")
        warnings.warn(
            "open_archive(pipe=) is deprecated: call archivey.open_pipe(source) to read "
            "a source as a pipe, and leave pipe= out otherwise. archivey 0.9.0 removes "
            "it.",
            DeprecationWarning,
            stacklevel=caller_stacklevel(),
        )
    return _open(
        "open_archive",
        source,
        format=format,
        streaming=streaming,
        pipe=pipe,
        seekable_members=seekable_members,
        concurrent_operations=concurrent_operations,
        password=password,
        config=config,
        on_diagnostic=on_diagnostic,
        on_source_read=on_source_read,
        source_read_step=source_read_step,
        parent=parent,
    )


@public_boundary
def open_pipe(
    source: SourceItem,
    *,
    format: ArchiveFormat | str | None = None,
    password: PasswordInput = None,
    config: ArchiveyConfig | None = None,
    on_diagnostic: OnDiagnostic | None = None,
    on_source_read: OnSourceRead | None = None,
    source_read_step: int | None = None,
    parent: ForwardArchiveReader | None = None,
    allow_temp_copy: bool = False,
) -> ForwardArchiveReader:
    """Open an archive that can be read only once, such as a pipe or an HTTP response.

    For a ``socket.socket``, pass its file object: ``makefile("rb")``.

    **Test your code on a ZIP.** A ZIP says only at its end what its members are. So in
    the loop over a ZIP, ``member.type``, ``is_file``, ``is_dir``, ``is_link``,
    ``mode``, ``comment`` and the other fields its index decides raise
    ``ArchiveyUsageError``, and ``extract_all()`` raises ``StreamNotSeekableError``.
    Code that passes on a TAR can fail on a ZIP, and it then fails on every ZIP that has
    a member, so one test shows it.

    One mistake raises nothing: code that uses only a member's name and data gets a
    symlink as a small file that holds the link's target. When the loop ends, the
    members it gave are filled in, and ``member.is_link`` says which those were. And a
    member is confirmed only when the loop ends without an error: the content of an
    uncompressed member can be made to look like a further member, which the ZIP's index
    then contradicts. ``allow_temp_copy=True`` avoids all of this: a ZIP is then copied,
    and its members are complete in the loop.

    The source is read once, front to back, from its current position to its end, and
    never seeks. Archivey does not copy the whole of it to disk or memory to make up for
    that. A source that could seek (a path, an open file, a ``BytesIO``) is read the
    same way, so code can be tested with a file and give the results it gives with a
    pipe. For a source that can seek, :func:`~archivey.open_archive` reads more formats
    and knows each member in full from the start; prefer it.

    The reader makes one pass over the members, like ``open_archive(streaming=True)``:
    use ``stream_members()``, iteration or ``extract_all()``.

    **Formats that need to seek.** A TAR, a ZIP and some others can be read this way as
    they are (user docs, "Reading from a pipe"). A RAR, 7z or ISO cannot, and raises
    ``StreamNotSeekableError``. ``allow_temp_copy=True`` reads those too: archivey
    copies the archive to a temporary file and reads that, so one call reads every
    format. Then nothing is read from the archive until all of it has arrived. A ZIP is
    copied as well. A format that needs no copy is still read as it arrives. An archive
    archivey does not recognise from its start is copied as well, because some formats,
    such as DMG, are recognised only at their end. So are ``.bz2`` and ``.xz`` files
    (not ``.tar.bz2`` or ``.tar.xz``), since a disk image can start like one: pass
    ``format=`` to read such a file as it arrives. ``on_source_read`` reports the reads
    of the source, so with a copy it runs only while the copy is made: raising there
    cannot stop a read of the members.

    The copy goes to the platform's temporary directory (``tempfile.gettempdir()``) and
    is removed when the reader closes. An archive larger than
    :attr:`SpoolLimits.max_bytes <archivey.config.SpoolLimits.max_bytes>`, 1 GiB unless
    ``config=`` says otherwise, raises ``ResourceLimitError``.

    The other arguments mean what they mean in :func:`~archivey.open_archive`.

    Raises what :func:`~archivey.open_archive` raises, except:

        StreamNotSeekableError: The format cannot be read as a pipe: one whose
            ``format_availability(format).required_source`` is ``SEEKABLE``, such as RAR,
            7z or ISO. ``allow_temp_copy=True`` reads it from a copy instead.
        ResourceLimitError: Also when ``allow_temp_copy=True`` and the archive is larger
            than ``SpoolLimits.max_bytes``.
        ArchiveyUsageError: Also for a directory, for a volume set (one stream cannot
            carry several files), and for a config that turns salvage on.
    """
    return _open(
        "open_pipe",
        source,
        format=format,
        streaming=True,
        pipe=True,
        seekable_members=False,
        concurrent_operations=False,
        password=password,
        config=config,
        on_diagnostic=on_diagnostic,
        on_source_read=on_source_read,
        source_read_step=source_read_step,
        parent=parent,
        allow_temp_copy=allow_temp_copy,
    )


def _open(
    function: str,
    source: OpenSourceInput,
    *,
    format: ArchiveFormat | str | None,
    streaming: bool,
    pipe: bool,
    seekable_members: bool,
    concurrent_operations: bool,
    password: PasswordInput,
    config: ArchiveyConfig | None,
    on_diagnostic: OnDiagnostic | None,
    on_source_read: OnSourceRead | None,
    source_read_step: int | None,
    parent: ForwardArchiveReader | None,
    allow_temp_copy: bool = False,
) -> ForwardArchiveReader:
    """The open both public openers share. ``function`` is the one called, for the
    errors about its arguments."""
    open_site = capture_open_site()

    check_bool(allow_temp_copy, call=f"{function}(allow_temp_copy=…)")

    format = _check_open_arguments(
        function=function,
        format=format,
        streaming=streaming,
        pipe=pipe,
        seekable_members=seekable_members,
        concurrent_operations=concurrent_operations,
        config=config,
        on_diagnostic=on_diagnostic,
        on_source_read=on_source_read,
        source_read_step=source_read_step,
        parent=parent,
        password=password,
    )
    if config is not None:
        effective_config = config
    elif parent is not None:
        effective_config = cast("BaseArchiveReader", parent)._config
    else:
        effective_config = _DEFAULT_CONFIG
    # Pipe mode is a single forward pass: the streaming access mode over a source
    # read as a pipe.
    streaming = streaming or pipe

    # The public surface is two booleans; everything below the entry point keeps
    # working in MemberStreams flags, held on the reader and its state. No public
    # attribute carries them and CostReceipt does not either.
    member_streams = MemberStreams(0)
    if seekable_members:
        member_streams |= MemberStreams.SEEKABLE
    if concurrent_operations:
        member_streams |= MemberStreams.CONCURRENT

    passwords = _PasswordCandidates.from_input(password)

    # A ``parent=`` reader given a config of its own still reports to its parent's
    # ``on_diagnostic`` unless this call names one; without one it uses the parent's
    # config, which already carries it.
    effective_config = config_with_callbacks(
        effective_config,
        on_diagnostic=on_diagnostic,
        inherit_from=(
            cast("BaseArchiveReader", parent)._config
            if parent is not None and config is not None
            else None
        ),
    )
    # Collector is created before detection so open + detect share one budget /
    # occurrence order, and reader.diagnostics covers both.
    collector = collector_from_config(effective_config)
    if pipe:
        _refuse_volume_list_as_pipe(source)
    # A reader reports its source's reads to this call's ``on_source_read``, or else to
    # its parent's (``_source_reads``); a ``parent=`` reader's reports say how deep it
    # is; each reader counts reads of its own source.
    source_reads = _source_reads(
        on_source_read,
        source_read_step,
        None if parent is None else cast("BaseArchiveReader", parent)._source_reads,
    )
    report = (
        None
        if source_reads is None
        else ReportReads(
            *source_reads,
            0 if parent is None else cast("BaseArchiveReader", parent)._nest_level + 1,
        )
    )
    resolved = resolve_source(
        source,
        discover_volumes=effective_config.discover_volumes,
        max_read_through=effective_config.max_read_through,
        pipe=pipe,
        report=report,
    )
    if pipe:
        resolved = _read_as_pipe(resolved)
    if report is not None:
        resolved.source.report_reads(
            report.callback, report.step, report.nest_level, after=resolved.reported
        )
    slot = _SourceSlot(resolved.source)
    try:
        with noting_fsspec_decoding(source):
            if allow_temp_copy:
                resolved = _copy_if_it_must_seek(
                    slot, resolved, format=format, config=effective_config
                )
            reader = _open_resolved(
                slot,
                resolved,
                format=format,
                streaming=streaming,
                pipe=pipe,
                passwords=passwords,
                config=effective_config,
                collector=collector,
                member_streams=member_streams,
                open_site=open_site,
                parent=cast("BaseArchiveReader | None", parent),
            )
    except BaseException:
        # Once a reader exists it closes its source; until then nobody else will.
        slot.current.close()
        raise
    # For a reader a later ``open_archive(parent=)`` names, to report to.
    cast("BaseArchiveReader", reader)._source_reads = source_reads
    return reader


def _source_reads(
    on_source_read: OnSourceRead | None,
    source_read_step: int | None,
    parent_reads: tuple[OnSourceRead, int] | None,
) -> tuple[OnSourceRead, int] | None:
    """The callback and step one opening call reports its source's reads to, or
    ``None`` when nothing is reported.

    A callback the call passes reports at the call's step (1 MiB if it passes none).
    Without one, a reader opened with ``parent=`` reports to its parent's callback, at
    the call's step if it passes one and at its parent's otherwise.
    """
    if on_source_read is not None:
        step = LOCAL_REPORT_STEP if source_read_step is None else source_read_step
        return (on_source_read, step)
    if parent_reads is None:
        return None
    callback, parent_step = parent_reads
    return (callback, parent_step if source_read_step is None else source_read_step)


def _start_may_be_lost(detected: FormatInfo | None) -> bool:
    """Whether the archive's start may be lost, for salvage mode's lost start
    (decision 9 of ``openspec/changes/archive/2026-12-06-salvage-mode/design.md``): the
    format came from ``format=`` (``detected`` is ``None``) or from the source name's
    extension, not from the archive's own bytes.

    Detection already falls back to the extension when no signature matches, and
    ``format=`` skips it, so either one picks the reader. ``SalvageState.lost_start``
    carries the answer to a reader whose search depends on it. RAR reads it: its first
    header is then found by the search from offset 0. CPIO and ar will read it (their
    salvage lands in a later PR). TAR does not: under salvage, a first header that
    does not parse is damage at offset 0 whatever the detection said. A reader
    without a salvage search reads, and fails, as it does without salvage.
    ``detect_format()`` does not change.
    """
    return detected is None or detected.detected_by == "extension"


def _volume_set_message(parts: int) -> str:
    return (
        f"open_pipe() reads one stream, and this source is a volume set of {parts} "
        "parts, which a single stream cannot join; open the set with open_archive(), "
        "without pipe=."
    )


def _refuse_volume_list_as_pipe(source: object) -> None:
    """Refuse a list of two or more parts under ``open_pipe()``, before anything reads
    or measures them: joining a list measures each caller stream in it."""
    if is_source_sequence(source):
        parts = len(source)
        if parts > 1:
            raise _UsageValueError(_volume_set_message(parts))


def _read_as_pipe(resolved: ResolvedSource) -> ResolvedSource:
    """The source ``open_pipe()`` reads: ``resolved``'s, read as a pipe.

    A source that cannot seek already is one, and so is a caller's stream, which
    :func:`resolve_source` wrapped before measuring it. A source archivey opened that
    can seek (a path, an fsspec ``OpenFile`` read by range) is wrapped here so that
    detection and the backend read it once, front to back, as a pipe carrying the same
    bytes and name, with no path, volume paths or size to go by. A directory has no
    bytes to carry, and a volume set found beside a path cannot be joined from one
    stream, so both are refused. A path that does not exist raises as in the other
    modes. Closes the source when it raises.
    """
    source = resolved.source
    path = source.path
    if path is not None:
        # Checked before the path is hidden: a missing or unreadable path raises
        # ``OSError`` as it does in the other modes, whatever ``format=`` names.
        try:
            os.stat(path)
        except OSError:
            source.close()
            raise
    if source.is_directory:
        source.close()
        raise _UsageValueError(
            "open_pipe() reads a stream of bytes, and a directory is not one; open the "
            "directory with open_archive(), without pipe=."
        )
    if resolved.volume_count > 1:
        source.close()
        raise _UsageValueError(_volume_set_message(resolved.volume_count))
    if not source.seekable():
        return resolved
    return replace(resolved, source=ArchiveSource.read_as_pipe(source))


def _copy_if_it_must_seek(
    slot: _SourceSlot,
    resolved: ResolvedSource,
    *,
    format: ArchiveFormat | None,
    config: ArchiveyConfig,
) -> ResolvedSource:
    """For ``open_pipe(allow_temp_copy=True)``: when the format cannot be read from the
    pipe, or is a ZIP, whose members would be incomplete, copy it to a temporary file,
    put that in ``slot`` and return it.

    The format is found here only to decide that: what this detection reports goes
    nowhere, and the open detects again, over the pipe (which replays what detection
    read) or over the copy, where it can read the whole file. A pipe whose start names
    no format is copied too, since some formats are named only by their end, and so is
    one whose start names a format that a marker at the end can overrule (a disk image
    starts with its first bzip2 or xz block). For any other format, what this open would
    refuse whatever the source is refused before the copy.
    """
    probe = probe_config(config)
    try:
        decision = _decide_format(
            slot,
            resolved,
            format=format,
            config=probe,
            collector=collector_from_config(probe),
        )
    except FormatDetectionError as exc:
        if from_source_callback(exc):
            raise
        found = ArchiveFormat.UNKNOWN
        may_be_another = False
    else:
        found = decision.format
        # Then the refusals below, which are about ``found``, wait for the copy: the
        # archive may be of a format that this open does read.
        may_be_another = format is None and get_registry().trailer_can_preempt(found)
        if not may_be_another:
            replacement = config.formats._replacement_for(found)
            _refuse_unopenable_format(config, decision, slot.current, replacement)
            if not _needs_seek(found, replacement) and _pipe_members_complete(
                found, replacement
            ):
                return resolved
            # Raises when the package that reads the format is missing.
            get_registry().reader_for_format(
                found,
                replacement=replacement,
                excluded=config.formats._libraries_off,
                chosen_codec=config.formats._codec_for(found.stream),
            )
    copied = copy_to_temporary_file(
        slot.current,
        limits=config.spool_limits,
        format=found,
        streams_if_named=may_be_another,
    )
    return replace(resolved, source=slot.replace(copied))


def _needs_seek(format: ArchiveFormat, replacement: type[ReadBackend] | None) -> bool:
    """Whether the reader this open would use for ``format`` needs a source that can
    seek."""
    if replacement is not None:
        return not replacement.SUPPORTS_STREAMING_NON_SEEKABLE
    return get_registry().needs_seekable_source(format)


def _pipe_members_complete(
    format: ArchiveFormat, replacement: type[ReadBackend] | None
) -> bool:
    """Whether a pass over a pipe hands out members of ``format`` with every field."""
    backend_cls = (
        replacement
        if replacement is not None
        else get_registry().registered_reader(format)
    )
    return backend_cls is None or backend_cls.PIPE_MEMBERS_COMPLETE


def _check_open_arguments(
    *,
    function: str = "open_archive",
    format: ArchiveFormat | str | None,
    streaming: bool,
    pipe: bool,
    seekable_members: bool,
    concurrent_operations: bool,
    config: ArchiveyConfig | None,
    on_diagnostic: OnDiagnostic | None,
    on_source_read: OnSourceRead | None,
    source_read_step: int | None,
    parent: ForwardArchiveReader | None,
    password: PasswordInput,
) -> ArchiveFormat | None:
    """Refuse the arguments of ``function`` that are wrong on their own or together,
    before anything is read; return ``format`` as an :class:`ArchiveFormat`.

    Also run by ``open_nested()`` before it opens the member, so a refused call opens
    nothing (no password callback, no solid block decoded).
    """
    format = coerce_archive_format(format, call=f"{function}(format=…)")
    if format is not None and format.container is ContainerFormat.UNKNOWN:
        # Detection's answer for "none of the above", not a format a caller can assert;
        # tested on the container so an unnamed pair such as (UNKNOWN, GZIP) is refused
        # too. Refused here rather than in coerce_archive_format:
        # format_availability(UNKNOWN) is a legitimate query that answers NONE.
        raise _UsageValueError(
            f"{function}(format=…) cannot open {format!r}, which names no format; "
            f"pass the archive's format, or None to auto-detect."
        )
    for flag_name, flag in (
        ("streaming", streaming),
        ("seekable_members", seekable_members),
        ("concurrent_operations", concurrent_operations),
    ):
        check_bool(flag, call=f"{function}({flag_name}=…)")
    check_config(config, call=f"{function}(config=…)")
    check_callable(on_diagnostic, call=f"{function}(on_diagnostic=…)")
    check_callable(on_source_read, call=f"{function}(on_source_read=…)")
    check_count(source_read_step, call=f"{function}(source_read_step=…)")
    _check_parent(parent, function)
    _PasswordCandidates.from_input(password)
    if function == "open_pipe":
        mode = "open_pipe()"
    else:
        mode = f"{function}({'pipe' if pipe else 'streaming'}=True)"
    if (streaming or pipe) and concurrent_operations:
        raise _UsageValueError(
            f"{mode} cannot be combined with "
            "concurrent_operations=True: a forward-only pass has one progressive decoder "
            "and cannot fan out concurrent member streams."
        )
    # Salvage needs a seekable source (salvage design Q9): a forward-only open is
    # refused when its config turns salvage on, its own or, with no ``config=``, the
    # one it inherits from ``parent=``. The format layer's internal
    # ``ReaderContext.open_nested`` (a TAR inside a gzip, say) does not come through
    # here and is not refused; the public ``ArchiveReader.open_nested`` is a caller
    # open and is.
    if config is not None:
        effective_config = config
    elif parent is not None:
        effective_config = cast("BaseArchiveReader", parent)._config
    else:
        effective_config = _DEFAULT_CONFIG
    if (streaming or pipe) and effective_config.salvage is not None:
        if config is not None:
            source_of_it = "a config that turns salvage on"
        elif function == "open_nested":
            source_of_it = "the config of the outer reader, which turns salvage on"
        else:
            source_of_it = "a parent= reader whose config turns salvage on"
        raise _UsageValueError(
            f"{mode} cannot be combined with {source_of_it} "
            "(ArchiveyConfig(salvage=...)): salvage needs random access to a "
            "seekable file. Save the stream to a file first, then open that file"
            + (
                "; or pass your config with salvage off, "
                "dataclasses.replace(config, salvage=None), to read it without salvage."
                if config is None
                else "."
            )
        )
    return format


def _check_parent(parent: object, function: str) -> None:
    """Refuse a ``parent=`` of ``function`` that is not a reader archivey
    returned, or whose nest is already as deep as a nest may go."""
    # Imported here: ``base_reader`` imports this module's neighbours.
    from archivey.internal.base_reader import BaseArchiveReader
    from archivey.internal.nesting import MAX_NESTED_DEPTH

    check_instance(parent, ForwardArchiveReader, call=f"{function}(parent=…)")
    if parent is None:
        return
    if not isinstance(parent, BaseArchiveReader):
        raise _UsageTypeError(
            f"{function}(parent=…) takes a reader that open_archive() or open_pipe() "
            f"returned, but got a {type(parent).__name__} built some other way."
        )
    if parent._nest_level >= MAX_NESTED_DEPTH:
        # ``open_nested()`` takes no ``parent=``: the reader it is called on is it.
        named = (
            "open_nested() was called on"
            if function == "open_nested"
            else f"{function}(parent=…) names"
        )
        raise UnsupportedFeatureError(
            f"archive nested more than {MAX_NESTED_DEPTH} archives deep: "
            f"{named} a reader already {parent._nest_level} "
            "archives inside its outermost one"
        )


def _refuse_format_off_by_policy(
    config: ArchiveyConfig, fmt: ArchiveFormat, archive_name: str | None
) -> None:
    """Raise ``UnsupportedFeatureError`` when ``config.formats`` does not allow ``fmt``."""
    refusal = config.formats._refusal(fmt)
    if refusal is not None:
        raise UnsupportedFeatureError(
            refusal, source_format=fmt, archive_name=archive_name
        )


def _refuse_for_replacement(
    replacement: type[ReadBackend],
    what: str,
    fmt: ArchiveFormat,
    archive_name: str | None,
) -> NoReturn:
    raise UnsupportedFeatureError(
        f"{fmt.display_name} is read by {replacement_name(replacement)} "
        f"(ArchiveyConfig.formats.replace), and a replacement plugin cannot read {what}.",
        source_format=fmt,
        archive_name=archive_name,
    )


class _SourceSlot:
    """The source an open is working on, closing each one it is replaced by."""

    def __init__(self, source: ArchiveSource) -> None:
        self.current = source

    def replace(self, source: ArchiveSource) -> ArchiveSource:
        old = self.current
        self.current = source
        old.close()
        return source


def _note_unused_arguments(
    backend_cls: type[ReadBackend],
    resolved_format: ArchiveFormat,
    *,
    archive_name: str | None,
    passwords: _PasswordCandidates,
    collector: DiagnosticCollector,
    replacement: type[ReadBackend] | None,
) -> None:
    """Emit the ``password=`` hygiene diagnostic for ``backend_cls``.

    Reads only class attributes, so it runs for a backend whose optional package is
    missing too. Both access-mode refusals call it first, so a refused open reports the
    same hygiene whichever half refuses it.

    For a ``replacement`` reader the text names the reader, not the format: ZIP, 7z
    and RAR carry encryption, so what cannot use the argument is the plugin.
    """
    fmt_name = resolved_format.display_name
    # `password=` is a *resource offered for use if needed*, not an
    # assertion about this archive, so a backend that cannot use one is a diagnostic
    # rather than a refusal (`dev-docs/topics/reading-members.md`). `format=` is
    # the assertion, and ``_decide_format`` still refuses it for a directory path.
    if passwords.has_concrete_passwords() and not backend_cls.SUPPORTS_PASSWORD:
        # Every form opens alike: none is refused. Only a concrete value is recorded,
        # because a provider callable offers a password only if asked, and a format
        # with no encryption never asks. A caller (the CLI, a batch job) can then pass
        # one provider everywhere without a warning on every TAR or gzip.
        if replacement is not None:
            message = (
                f"password= was supplied for {fmt_name}, but {replacement_name(replacement)} "
                "reads it (ArchiveyConfig.formats.replace) and takes no password; it "
                "will not be used."
            )
            reason = "replacement reader takes no password"
        else:
            message = (
                f"password= was supplied for {fmt_name}, which carries no encryption "
                "a password could unlock; it will not be used."
            )
            reason = "format carries no encryption"
        collector.emit(
            code=DiagnosticCode.PASSWORD_ARGUMENT_UNUSED,
            message=message,
            context=UnusedArgumentContext(
                archive_name=archive_name,
                argument="password",
                format=fmt_name,
                reason=reason,
            ),
        )


@dataclass(frozen=True)
class _FormatDecision:
    """What :func:`_decide_format` settled for an open: the source and its format."""

    resolved: ResolvedSource
    """The source to read. A followed stub replaces the one the caller named."""

    format: ArchiveFormat
    """The format to open the source as."""

    detected: FormatInfo | None
    """Detection's answer, or ``None`` when detection did not run: the caller passed
    ``format=``, or the source is a directory."""

    format_info: FormatInfo | None
    """What ``reader.format_info`` reports: ``detected``, or the fixed answer
    :func:`detect_format` gives a directory."""


def _decide_format(
    slot: _SourceSlot,
    resolved: ResolvedSource,
    *,
    format: ArchiveFormat | None,
    config: ArchiveyConfig,
    collector: DiagnosticCollector,
) -> _FormatDecision:
    """Settle which format to open the source as: the directory, ``format=``, or
    detection.

    May switch ``slot`` to the split volume beside a stub-only ``.exe`` / ``.sfx``.
    Raises for a lone numbered volume; for a ``format=`` that conflicts with the source
    either way round (a directory path with a file format, or a file or stream with
    ``DIRECTORY``); when following a stub finds a volume of another container than
    ``format=``, or a volume that is a symbolic link; and when detection finds nothing.
    """
    archive_source = slot.current
    archive_name = resolved.archive_name

    # Numbered 7-Zip parts (``.7z.NNN`` / ``.zip.NNN`` / ``.exe.NNN``) and Info-ZIP
    # ``.zNN``: middle/last parts often have no magic at offset 0, so detection
    # would raise FormatDetectionError or CorruptionError. Refuse by name first.
    # A joined set has ``volume_count > 1`` and is skipped. An explicit
    # ``format=TAR_GZ`` (etc.) is honoured or refused as a format conflict, never
    # rewritten as a volume error.
    #
    # A lone later numbered part names the missing siblings (``TruncatedError``). Info-ZIP
    # ``.zNN`` stays the ZIP rejoin-first ``UnsupportedFeatureError`` — those are
    # never concatenated.
    _refuse_unjoined_volume_names(
        resolved, format, archive_name, discover_volumes=config.discover_volumes
    )

    if archive_source.is_directory:
        # Silently overruling format= here would hand back a reader over the directory
        # tree for a caller who asserted something else -- the wrong data, succeeding.
        # Every other explicit-format conflict is refused loudly; so is this one.
        if format is not None and format != ArchiveFormat.DIRECTORY:
            assert archive_source.path is not None  # the directory form has a path
            # DR-15's value half: format= conflicts with what the source is.
            raise _UsageValueError(
                f"{archive_name or display_path(archive_source.path)} is a directory, but format="
                f"{format!r} was requested. Pass a path to an archive file, or "
                f"format=ArchiveFormat.DIRECTORY to read the directory tree."
            )
        # A directory is decided without running detection, but ``detect_format``
        # gives it a fixed answer, so the reader reports that answer too.
        return _FormatDecision(
            resolved=resolved,
            format=ArchiveFormat.DIRECTORY,
            detected=None,
            format_info=directory_format_info() if format is None else None,
        )
    if format is not None and format.container is ContainerFormat.DIRECTORY:
        # The mirror of the conflict above, refused the same way; tested on the
        # container, so an unnamed pair such as (DIRECTORY, GZIP) gets this message
        # rather than "no read backend". A path the OS cannot stat (missing, under a
        # file, a symlink loop) raises the OS's own error first, as it does under every
        # other format=; Path.exists() would fold all of those into "missing".
        if archive_source.path is not None:
            os.stat(archive_source.path)
        where = archive_name or (
            display_path(archive_source.path)
            if archive_source.path is not None
            else "The source stream"
        )
        # DR-15's value half: format= conflicts with what the source is.
        raise _UsageValueError(
            f"{where} is not a directory, but format={format!r} was requested. Pass a "
            f"directory path, or the archive's own format (or None to auto-detect)."
        )

    if format is None:
        # A non-seekable source keeps what detection peeks in its own replay prefix,
        # so the backend gets the same object and reads those bytes first.
        # Probe *this* file only. Public detect_format follows a stub-only exe to
        # the volume beside it; doing that here would report 7z/ZIP while still
        # handing the stub bytes to the backend.
        try:
            detected = detect_format_into(
                archive_source,
                config=config,
                collector=collector,
                follow_stub_volumes=False,
            )
        except FormatDetectionError as exc:
            if from_source_callback(exc):
                raise  # a stop from ``on_source_read``, not a format miss
            followed = _follow_stub_volume(slot, format, config)
            if followed is None:
                raise
            resolved = followed
            try:
                detected = detect_format_into(
                    slot.current, config=config, collector=collector
                )
            except FormatDetectionError as volume_exc:
                if not from_source_callback(volume_exc):
                    # Both passes missed. The error lists what either one left out, as
                    # ``detect_format``'s does, which shares one receipt between them.
                    volume_exc.unavailable_tiers = tuple(
                        dict.fromkeys(
                            exc.unavailable_tiers + volume_exc.unavailable_tiers
                        )
                    )
                raise
        return _FormatDecision(
            resolved=resolved,
            format=detected.format,
            detected=detected,
            format_info=detected,
        )

    if archive_source.path is not None and is_sfx_stub_name(archive_source.path.name):
        # format= follows a stub-only miss too, as auto-detection does: otherwise
        # detect_format(p) followed by open_archive(p, format=info.format) would open
        # the executable stub's bytes as ZIP/7z while auto-detection joins the split
        # set beside it.
        try:
            detect_format(
                archive_source,
                config=probe_config(config),
                follow_stub_volumes=False,
            )
        except FormatDetectionError:
            resolved = _follow_stub_volume(slot, format, config) or resolved
    return _FormatDecision(
        resolved=resolved, format=format, detected=None, format_info=None
    )


def _refuse_unopenable_format(
    config: ArchiveyConfig,
    decision: _FormatDecision,
    archive_source: ArchiveSource,
    replacement: type[ReadBackend] | None,
) -> None:
    """Refuse a format this open can never read, whatever the access mode.

    Covers, in order: a format ``config.formats`` turns off, what a replacement plugin
    cannot read, a replacement package that is not there, a volume set for a format
    without volumes, a raw CD sector image, and a recognised-only format. All of these
    come before the lookup of the registered backend, so the caller is not told to
    install its package for an open that would fail anyway.
    """
    resolved_format = decision.format
    archive_name = decision.resolved.archive_name

    # The caller's format policy first: a format it turns off is refused whatever else
    # would be said about the file, so the caller is not told to install a package or
    # buffer a pipe for a format it does not want to open.
    _refuse_format_off_by_policy(config, resolved_format, archive_name)
    if replacement is not None:
        # A replacement gets what any indexed plugin gets: the archive from its start,
        # in one file. What the built-in reader does around that is not offered.
        if decision.resolved.volume_count > 1:
            _refuse_for_replacement(
                replacement, "a multi-volume set", resolved_format, archive_name
            )
        # Best effort: ``prefixed`` is what detection found. A file whose name names
        # the format and whose first bytes are not an executable header or ``#!`` is
        # guessed from the name with no search for a prefix, and reaches the
        # replacement, which then sees any prefix as its own bytes.
        if decision.detected is not None and decision.detected.prefixed:
            _refuse_for_replacement(
                replacement,
                "an archive behind a prefix (a self-extracting stub or other leading "
                "bytes)",
                resolved_format,
                archive_name,
            )
        if replacement.READS_FOR is not None:
            # A stand-in for a package that cannot read the format here. What it says
            # about its source is not known, so this comes before any check of that.
            get_registry().reader_for_format(
                resolved_format,
                replacement=replacement,
                excluded=config.formats._libraries_off,
            )

    # ZIP is here for 7-Zip's ``-v`` byte slices, which rejoin into an ordinary ZIP,
    # and for Info-ZIP's ``zip -s`` spanned sets, whose parts are joined the same way
    # and whose (disk, offset) pairs the ZIP parser moves into the join. ARJ's
    # and CAB's readers go from one volume of the join to the next. A set named
    # as byte slices of one file (``x.tar.gz.part01`` …) is that file once joined,
    # so it is read whatever its format; so is a GNU ``tar -M`` set once the headers
    # between its volumes are dropped (``volumes._stitched_tar_volumes``).
    if (
        decision.resolved.volume_count > 1
        and not archive_source.is_byte_slices
        and resolved_format.container
        not in (
            ContainerFormat.SEVEN_Z,
            ContainerFormat.RAR,
            ContainerFormat.ZIP,
            ContainerFormat("arj"),
            ContainerFormat("cab"),
        )
    ):
        raise UnsupportedFeatureError(
            f"Format {resolved_format!r} does not support multi-volume archives.",
            source_format=resolved_format,
            archive_name=archive_name,
        )

    # What a replacement reader cannot be given: an ISO's raw CD sectors, which only
    # archivey's own reader strips. A non-seekable source is left to the read-once
    # refusal in _backend_for_source.
    entry = handler_entry(resolved_format) if replacement is not None else None
    if (
        entry is not None
        and entry.refused_for_replacement is not None
        and archive_source.seekable()
    ):
        assert replacement is not None
        check = cast(
            "Callable[[bytes], str | None]",
            load_entry_path(entry.refused_for_replacement),
        )
        start = archive_source.tell()
        try:
            head = archive_source.read(64)
        finally:
            archive_source.seek(start)
        what = check(head)
        if what is not None:
            _refuse_for_replacement(replacement, what, resolved_format, archive_name)

    # A backend with ``READ_IMPLEMENTED`` false (none is built in) is registered so
    # detection can name its format and this refusal can carry ``archive_name``. It
    # comes before ``reader_for_format``, which raises the same text but takes no
    # archive name. Such a backend's own ``open_read`` must raise the same refusal
    # too; nothing provides that.
    unread_message = get_registry().unread_format_message(resolved_format)
    if unread_message is not None:
        raise UnsupportedFeatureError(
            unread_message,
            source_format=resolved_format,
            archive_name=archive_name,
        )


def _backend_for_source(
    decision: _FormatDecision,
    archive_source: ArchiveSource,
    replacement: type[ReadBackend] | None,
    *,
    pipe: bool,
    passwords: _PasswordCandidates,
    config: ArchiveyConfig,
    collector: DiagnosticCollector,
) -> type[ReadBackend]:
    """Look up the backend class for the format, and refuse a source it cannot read.

    A non-seekable source is refused in two halves. The capability half refuses a
    format that cannot be read as a pipe, before the availability check; the mode
    half refuses a source that cannot seek outside ``open_pipe()``, after it. Under
    ``open_pipe()`` the source never seeks (``_read_as_pipe``), so only the capability
    half applies. Both emit the ``password=`` diagnostic first.
    Raises ``PackageNotInstalledError`` when the backend's optional package is
    missing.
    """
    resolved_format = decision.format
    archive_name = decision.resolved.archive_name
    registry = get_registry()

    # Access-mode contract: no mode implicitly buffers a pipe, and only open_pipe()
    # reads one. Pipe mode still needs a format that reads front to back (TAR, CPIO,
    # raw codecs); ZIP, RAR, 7z and ISO do not.
    source_is_read_once = (
        not archive_source.is_directory and not archive_source.seekable()
    )
    # Detection reads the start of the source; ``format=`` skips it, so the source is
    # still where the caller left it and the refusals below can say so.
    detection_read = decision.detected is not None
    # Capability first, mode second: for a format that cannot be read as a pipe the
    # requested mode is not what went wrong, so every mode gets the one message
    # naming the only fix. Proposing open_pipe() here would send the caller into a
    # second refusal explaining the retry could never have worked. Ahead of the
    # availability check for the same reason: a piped archive of a plugin format whose
    # package is missing would otherwise be told to install it, and only then that a
    # pipe cannot be read.
    #
    # The argument-hygiene diagnostics still run first, as they do ahead of the mode
    # half below: a refused open reports the same ``password=``
    # diagnostic whichever half refuses it. They read only class attributes, so they
    # need no optional package.
    if source_is_read_once and _needs_seek(resolved_format, replacement):
        refused_cls = (
            replacement
            if replacement is not None
            else registry.registered_reader(resolved_format)
        )
        assert refused_cls is not None  # needs_seekable_source is False without one
        _note_unused_arguments(
            refused_cls,
            resolved_format,
            archive_name=archive_name,
            passwords=passwords,
            collector=collector,
            replacement=replacement,
        )
        if archive_source.piped_from_seekable:
            # The caller's object can seek; only open_pipe() made it a pipe.
            message = (
                f"Format {resolved_format.display_name} cannot be read as a pipe "
                f"({refused_cls.NON_SEEKABLE_REASON}). Open it again with "
                "open_archive(), without pipe=, from the position where the archive "
                "starts (where the stream was when this call began)."
            )
        else:
            # One message whatever the mode: only a copy makes this source readable.
            message = (
                f"Format {resolved_format.display_name} cannot be read from a source "
                f"that cannot seek, in any mode ({refused_cls.NON_SEEKABLE_REASON}). "
                + (
                    "Detection has already read from this source, so copy the "
                    "archive from its start to a file or a BytesIO and open that, or "
                    "open a new source with archivey.open_pipe(allow_temp_copy=True), "
                    "which makes the copy."
                    if detection_read
                    else "Copy the archive to a file or a BytesIO and open that, or use "
                    "archivey.open_pipe(allow_temp_copy=True), which makes the copy."
                )
            )
        raise StreamNotSeekableError(
            message,
            source_format=resolved_format,
            archive_name=archive_name,
        )

    backend_cls = registry.reader_for_format(
        resolved_format,
        replacement=replacement,
        excluded=config.formats._libraries_off,
        chosen_codec=config.formats._codec_for(resolved_format.stream),
    )

    # The capability half above emits these too, so either refusal half reports them.
    _note_unused_arguments(
        backend_cls,
        resolved_format,
        archive_name=archive_name,
        passwords=passwords,
        collector=collector,
        replacement=replacement,
    )

    # The mode half of the access-mode refusal; the capability half is above. This one
    # stays after the availability check: the format can be read from a pipe, so the
    # missing package is a real step on the way, not a detour.
    if source_is_read_once and not pipe:
        raise StreamNotSeekableError(
            f"This {resolved_format.display_name} source cannot seek, so it can be "
            "read only as a pipe, which can differ from reading a file (for example, "
            "a ZIP's permissions and symlinks arrive only at its end, and damaged "
            "data can lose more). "
            + (
                "Detection has already read from this source, so open a new one: "
                "read it that way with archivey.open_pipe(), or copy the archive to a "
                "file or a BytesIO first."
                if detection_read
                else "Nothing has been read from this source yet: read it "
                "that way with archivey.open_pipe(), or copy the archive to a file or a "
                "BytesIO first."
            ),
            source_format=resolved_format,
            archive_name=archive_name,
        )
    return backend_cls


def _open_resolved(
    slot: _SourceSlot,
    resolved: ResolvedSource,
    *,
    format: ArchiveFormat | None,
    streaming: bool,
    pipe: bool,
    passwords: _PasswordCandidates,
    config: ArchiveyConfig,
    collector: DiagnosticCollector,
    member_streams: MemberStreams,
    open_site: OpenSite | None,
    parent: BaseArchiveReader | None = None,
) -> ArchiveReader:
    """Detect the format of a resolved source and hand it to its backend.

    Three steps: :func:`_decide_format` settles the format, the two refusal helpers
    turn away what cannot be read, and the backend builds the reader over the payload
    region detection found.

    ``slot`` holds the one source detection and the backend read. It changes when a
    self-extracting stub is followed to its volume or a RAR set is reopened from volume
    1; ``open_archive`` closes whatever it holds if this raises.
    """
    decision = _decide_format(
        slot, resolved, format=format, config=config, collector=collector
    )
    archive_source = slot.current
    archive_name = decision.resolved.archive_name
    resolved_format = decision.format
    detected = decision.detected
    if detected is None:
        # ``format=`` skipped detection, which records this otherwise
        # (``detect_format_into``).
        emit_source_change_undetectable(archive_source, collector, archive_name)

    replacement = config.formats._replacement_for(resolved_format)
    _refuse_unopenable_format(config, decision, archive_source, replacement)
    backend_cls = _backend_for_source(
        decision,
        archive_source,
        replacement,
        pipe=pipe,
        passwords=passwords,
        config=config,
        collector=collector,
    )

    # Mid-file seekable streams: rebase so every backend sees tell()==0 at the first
    # archive byte (done after detection, which peeked from the same origin).
    if archive_source.seekable():
        archive_source.rebase_to_current_position()

    # A self-extracting source has an executable stub before the archive; detection
    # reports where the payload starts and the backend opens there. Handed over as an
    # explicit argument rather than by slicing here, so a path source stays a path:
    # RAR needs one to hand `unrar`, and turning it into a stream would spill the whole
    # archive to a temp file for every compressed member
    # (`RarSpool.ensure_archive_path`). The argument carries the same promise a slice
    # would — see `ReadBackend.open_read`.
    payload_offset = detected.payload_offset if detected is not None else 0
    # Where the archive's region ends: a signed executable's certificate table follows
    # it. Passed beside the start, with the same promise (``ReadBackend.open_read``).
    # Detection reads it from the executable's headers when it judged the prefix. Any
    # other open reads it here from the same headers: a forced ``format=``, and a
    # format detection took from the name with the scan off or cut short. So every
    # open reads the same region and lists the same members: what an archive holds
    # never depends on whether its format was named, nor on the detection budget.
    payload_end = (
        detected.payload_end
        if detected is not None and detected.prefixed
        else _forced_payload_end(archive_source, backend_cls)
    )

    # An empty listing is only interesting when the bytes never confirmed the format.
    # That is known here and the listing is not, so carry it to the reader rather than
    # adding a parameter to every backend's open_read for a fact none of them reads.
    # Built before the backend, so an error raised while the reader is built gets the
    # same unconfirmed-format stamp as every later one.
    provenance = _format_provenance(
        archive_source.path,
        format,
        detected,
        is_directory=archive_source.is_directory,
    )
    backend = backend_cls()
    reader: ArchiveReader | None = None
    # What the reader emits while it is built is the listing's too: a backend that
    # reads its index at open (ZIP's central directory) reports there what a TAR walk
    # reports later. The reader takes the scope over below, so its later walk steps
    # count in the same one (``verify_all()`` reports it).
    opening = collector.new_scope()
    try:
        # A backend that reads its index while it is built can take a change of a
        # remote object for damage it salvages or reports; the open ends with the
        # change instead (``dev-docs/topics/remote-archives.md``).
        with raising_source_change(archive_source.remote_sources):
            # Only the backend's build sees the parent and the salvage request, so
            # detection's callbacks cannot join the nest; the first reader built
            # takes both.
            salvage = config.salvage is not None
            with (
                joining(parent),
                requesting_salvage(
                    salvage,
                    supported=backend_cls.SUPPORTS_SALVAGE,
                    lost_start=_start_may_be_lost(detected),
                ),
                collector.inside(opening),
            ):
                reader = backend.open_read(
                    archive_source,
                    format=resolved_format,
                    streaming=streaming,
                    passwords=passwords,
                    encoding=config.fallback_encoding,
                    archive_name=archive_name,
                    config=config,
                    collector=collector,
                    member_streams=member_streams,
                    open_site=open_site,
                    start_offset=payload_offset,
                    end_offset=payload_end,
                    program_resources=_program_resources(archive_source, backend_cls),
                )
            if reader._nest_parent is not parent:
                raise AssertionError(
                    f"{backend_cls.__name__}.open_read built a reader that did not "
                    f"join open_archive(parent=)'s nest"
                )
            if reader._salvage_mode.requested is not salvage:
                raise AssertionError(
                    f"{backend_cls.__name__}.open_read built a reader that did not "
                    f"take the config's salvage request"
                )
            reader._format_provenance = provenance
            reader._format_info = decision.format_info
            # After provenance, so an open-time decode failure carries
            # format_unconfirmed.
            # Not inside ``opening``: a backend's check may read member data (a
            # single-file reader decodes a byte of its member), which is no listing.
            reader._validate_at_open()
            reader._adopt_listing_scope(opening)
    except BaseException as exc:
        if reader is not None:
            reader.close()
        typed = archivey_error_in(exc)
        if typed is not None and reader is None and detected is None:
            _name_script_archive(typed, archive_source, resolved_format)
        if typed is not None and (
            reader is None or isinstance(typed, SourceChangedError)
        ):
            # A backend that reads its first headers while it is built (7z, RAR,
            # ZIP) raises before the reader that stamps its errors exists, and the
            # change that ends the open is raised past it. Stamp them here, so a cut
            # download names the file and the format, and says when only the
            # filename chose that format, as every later error does. An error from
            # the built reader's own check is the reader's to stamp.
            stamp_error_context(
                typed,
                archive_format=resolved_format,
                archive_name=archive_name,
                provenance=provenance,
                collector=collector,
            )
        raise
    return reader


@public_boundary
def open_stream(
    source: SourceItem,
    *,
    format: StreamFormat | ArchiveFormat | str | None = None,
    seekable: bool = False,
    config: ArchiveyConfig | None = None,
    on_diagnostic: OnDiagnostic | None = None,
    on_source_read: OnSourceRead | None = None,
    source_read_step: int | None = None,
) -> ArchiveStream:
    """Open a single-file compressed stream and return a decompressing stream.

    This is the entry point for a bare ``.gz`` / ``.bz2`` / ``.xz`` /
    … payload (no archive container). ``seekable`` is the same capability
    :func:`open_archive` spells ``seekable_members``; concurrency is not a concept here
    — the call returns exactly one stream — so there is no counterpart to
    ``concurrent_operations``.

    ``source`` is a path, a binary stream, or an ``fsspec.core.OpenFile`` read by range
    requests, as for :func:`open_archive`. An ``OpenFile`` opened with a
    ``compression=`` raises :class:`ArchiveyUsageError`: fsspec would hand over the
    bytes already decoded, so open it with ``compression=None``.

    ``seekable=False`` (the default) returns a forward-only stream: ``seekable()`` is
    ``False``, ``seek()`` raises ``io.UnsupportedOperation``, and no seek index is
    built. A sequential read can still use an accelerator: ``AUTO`` picks rapidgzip for
    a large gzip or bzip2 that qualifies
    (:attr:`~archivey.ArchiveyConfig.use_rapidgzip`), and ``ON`` asks for it. Set it
    to ``OFF`` to keep it out. Pass ``seekable=True`` to opt into
    seeking: native indexes, the accelerator under ``AUTO``, and a diagnostic for a
    seek back that decompresses much of the stream again.

    ``format`` accepts a :class:`~archivey.StreamFormat`, a raw-stream
    :class:`~archivey.ArchiveFormat` (e.g. ``ArchiveFormat.GZ``), a compressed-tar
    :class:`~archivey.ArchiveFormat` (e.g. ``ArchiveFormat.TAR_GZ``), or ``None`` to
    auto-detect.

    For a compressed tar (``.tar.gz``, ``.tar.xz``, …), whether detected or passed as
    ``format=ArchiveFormat.TAR_GZ`` and so on, the returned stream removes the
    compression layer only and yields the tar bytes, as ``gzip.open`` does;
    ``open_pipe(open_stream(p))`` then lists the same members as
    ``open_archive(p)``. Any other container (ZIP, 7z, RAR, ISO, an uncompressed tar)
    has no compression layer to remove: detecting one raises
    :class:`~archivey.FormatDetectionError`, and passing one as ``format=`` raises
    :class:`~archivey.ArchiveyUsageError`. Use :func:`open_archive` for those.

    ``on_diagnostic`` and ``on_source_read`` are called as for :func:`open_archive`:
    with each diagnostic the policy collects or raises, and with a
    :class:`~archivey.types.SourceProgress` as the stream's source is read, at the
    ``source_read_step`` given (1 MiB by default, 0 for every read).

    A stream must be blocking: when a non-blocking one has nothing ready (its ``read``
    returns ``None``), opening or reading raises ``BlockingIOError``, not an archivey
    error.

    Reading the returned stream raises ``CorruptionError`` (or ``TruncatedError``) for
    damaged data, on the read that finds it.

    Raises:
        FormatDetectionError: No compression format matches the source, or the source is
            an archive container (ZIP, 7z, RAR, ISO, an uncompressed tar).
        StreamNotSeekableError: ``seekable=True`` and the source cannot seek.
        ResourceLimitError: The stream asks a decoder for more memory than
            :class:`~archivey.config.DecoderLimits` allows, raised by the read of the returned
            stream that starts the decoder; or it decodes past
            ``DecoderLimits.max_ratio`` of the compressed bytes, raised by the read or
            seek that crosses it, as a member read of the same bytes through
            :func:`open_archive` is.
        UnsupportedFeatureError: ``config.formats`` does not allow the format.
        PackageNotInstalledError: The format needs an optional package that is not
            installed.
        DiagnosticRaisedError: A diagnostic that the :class:`~archivey.DiagnosticPolicy`
            in the config raises on, recorded while the stream is detected or opened.
        ArchiveyUsageError: One argument has a type or value the call cannot use (then
            also a ``TypeError`` or ``ValueError``): a directory path, or a container
            format passed as ``format=``.
        FileNotFoundError: The path does not exist.
    """
    # Before any I/O: a value of neither format type must not fall through to
    # auto-detection, which would silently discard the caller's assertion.
    format = coerce_stream_or_archive_format(format, call="open_stream(format=…)")
    if (
        isinstance(format, ArchiveFormat)
        and format.container is ContainerFormat.UNKNOWN
    ):
        # Not a container: detection's answer for "none of the above". Refused here,
        # as open_archive refuses it, so a missing path or a directory does not answer
        # first; the container refusal in _resolve_stream_format would also send the
        # caller to open_archive, which refuses it as well.
        raise _UsageValueError(
            f"open_stream cannot open {format!r}, which names no format; pass a "
            "StreamFormat or a raw-stream ArchiveFormat (e.g. ArchiveFormat.GZ), "
            "or None to auto-detect."
        )
    check_bool(seekable, call="open_stream(seekable=…)")
    check_config(config, call="open_stream(config=…)")
    check_callable(on_diagnostic, call="open_stream(on_diagnostic=…)")
    check_callable(on_source_read, call="open_stream(on_source_read=…)")
    check_count(source_read_step, call="open_stream(source_read_step=…)")

    effective_config = config_with_callbacks(
        config if config is not None else _DEFAULT_CONFIG,
        on_diagnostic=on_diagnostic,
    )
    collector = collector_from_config(effective_config)

    if is_open_file(source):
        refuse_compressed_open_file_stream(source)
        # Read by range through the fetch planner, as open_archive reads it. It has no
        # caller position to rebase to: archivey opened nothing, so offset 0 is the
        # object's start.
        codec_input = resolve_source(
            source, max_read_through=effective_config.max_read_through
        ).source
        if format is not None:
            # ``format=`` skips detection, which records it otherwise.
            try:
                emit_source_change_undetectable(
                    codec_input, collector, codec_input.name
                )
            except BaseException:
                codec_input.close()
                raise
    elif isinstance(source, (str, Path)):
        check_path_not_empty(source, call="open_stream()")
        refuse_url_string(source)
        path = Path(source)
        if path.is_dir():
            # Split out of the is_file() check: a directory exists, so "not found" sends
            # the caller looking for a missing file. open_archive() reads the same path
            # happily as a directory archive, which is the likely intent. DR-15's
            # value half: the path is a usable type whose value this call refuses.
            raise _UsageValueError(
                f"{display_path(path)} is a directory, not a compressed stream; "
                f"use open_archive() to read a directory tree"
            )
        if not path.exists():
            # errno and filename set, as open() sets them, so callers that format
            # OSError by its fields (the CLI does) report it like any missing path.
            raise FileNotFoundError(
                errno.ENOENT, "Compressed stream not found", str(path)
            )
        # A FIFO or device path is a non-seekable source with no path, read once
        # through the source, exactly as open_archive reads it.
        codec_input = ArchiveSource.for_path(path)
    else:
        if not is_stream(source):
            raise_if_text_stream(source)
            raise_if_write_only_stream(source)
            raise _UsageTypeError(
                f"open_stream source must be a path or binary stream, got {type(source)!r}"
            )
        # The same boundary open_archive uses: full-count, borrowed, bounded, and a
        # replay prefix for detection when the stream cannot be rewound. A codec — or a
        # seek-index accelerator reading the source itself — must not mistake a legal
        # short ``read(n)`` for a truncated stream.
        codec_input = ArchiveSource.for_stream(source)
    source_reads = _source_reads(on_source_read, source_read_step, None)
    if source_reads is not None:
        codec_input.report_reads(*source_reads)
    # The mid-stream origin contract: the payload starts where the caller left a stream
    # (a path or an ``OpenFile`` is at 0). After the reports are set up, which count
    # from the start of the file.
    codec_input.rebase_to_current_position()
    # The returned stream owns the source from here, as a reader does: closing it closes
    # the source (which never closes the caller's object), and so does any refusal
    # before there is a stream to close.
    try:
        return _open_stream_from_source(
            codec_input, format, seekable, effective_config, collector
        )
    except BaseException:
        codec_input.close()
        raise


def _open_stream_from_source(
    codec_input: ArchiveSource,
    format: StreamFormat | ArchiveFormat | None,
    seekable: bool,
    effective_config: ArchiveyConfig,
    collector: DiagnosticCollector,
) -> ArchiveStream:
    """Decide the codec for ``codec_input`` and return the decompressing stream.

    The second half of :func:`open_stream`, after the source is built: the caller
    closes ``codec_input`` if this raises, and the returned stream closes it after.
    """
    source_is_seekable = codec_input.seekable()

    if seekable and not source_is_seekable:
        raise StreamNotSeekableError(
            "open_stream(seekable=True) requires a seekable source. Buffer the stream "
            "to disk or a BytesIO and reopen, or open with seekable=False for a "
            "forward-only pass."
        )

    opened_format, stream_format, provenance = _resolve_stream_format(
        format, codec_input, collector, effective_config
    )
    # Only an explicit format= can be UNCOMPRESSED: detection never returns a
    # RAW_STREAM/UNCOMPRESSED pair, so this is the caller's mistake, not the input's.
    if stream_format is StreamFormat.UNCOMPRESSED:
        raise _UsageValueError(
            "open_stream requires a compressed stream format "
            f"(got {stream_format!r}); use open_archive for uncompressed containers."
        )
    # The format the stream is, as open_archive would name it: a bare StreamFormat is
    # its raw stream, and a compressed tar stays a tar, so a policy that refuses TAR
    # refuses its gzip layer here too.
    _refuse_format_off_by_policy(
        effective_config, opened_format, source_name(codec_input)
    )

    if get_registry().knows_unusable_name(stream_format):
        # The name of an installed package that cannot be used: this raises with why.
        get_registry().reader_for_format(
            ArchiveFormat(ContainerFormat.RAW_STREAM, stream_format)
        )
    if get_registry().knows_unusable_name(opened_format.container):
        get_registry().reader_for_format(opened_format)
    codec = codec_for_stream_format(stream_format)
    # The codec stream is the whole source, so bytes after its end are reported.
    stream_config = replace(
        stream_config_from_archivey(
            effective_config,
            streaming=False,
            seekable=seekable and source_is_seekable,
        ),
        chosen_codec=effective_config.formats._codec_for(stream_format),
        report_trailing_data=True,
    )
    # A path goes to the codec as a path: it opens its own handles and can use
    # path-only accelerator features, and the source then never opens one.
    codec_source: str | BinaryIO
    if codec_input.codec_path is not None:
        codec_source = str(codec_input.codec_path)
    elif source_is_seekable:
        codec_source = codec_input
    else:
        # What has arrived, one read of the source per feed, as the readers feed a
        # codec (``BaseArchiveReader._codec_input``).
        codec_source = OneReadEachStream(cast("BinaryIO", codec_input.arrived_view()))
    stream = open_codec_stream(
        codec,
        codec_source,
        config=stream_config,
        stamp=_stream_error_stamp(
            opened_format, source_name(codec_input), provenance, collector
        ),
        collector=collector,
        seekable=seekable and source_is_seekable,
        on_close=codec_input.close,
    )
    try:
        _hold_stream_to_ratio(stream, codec_input, effective_config.decoder_limits)
    except BaseException:
        # The source can fail its look at the end. The decoder is open already, and the
        # error's traceback would keep it.
        with contextlib.suppress(Exception):
            stream.close()
        raise
    return stream


def _stream_error_stamp(
    archive_format: ArchiveFormat,
    archive_name: str | None,
    provenance: FormatProvenance,
    collector: DiagnosticCollector,
) -> Callable[[ArchiveyError], None]:
    """What a reader does to each error it raises, for a stream that has no reader: name
    the source and the format, and say when only a guess chose that format. The guess is
    one fact per stream, so its diagnostic is emitted for the first such error only."""
    claimed = False

    def claim() -> bool:
        nonlocal claimed
        first, claimed = not claimed, True
        return first

    def stamp(exc: ArchiveyError) -> None:
        stamp_error_context(
            exc,
            archive_format=archive_format,
            archive_name=archive_name,
            provenance=provenance,
            collector=collector,
            claim_diagnostic=claim,
        )

    return stamp


def _hold_stream_to_ratio(
    stream: ArchiveStreamImpl, codec_input: ArchiveSource, limits: DecoderLimits
) -> None:
    """Hold the decoded stream to ``limits.max_ratio`` of the compressed bytes, as a
    member read of the same bytes through :func:`open_archive` is held (DR-9).

    The denominator is the compressed length, found as a member read of the same bytes
    finds it (``SingleFileReader._probe_compressed_size``), in this order:

    - the source's size hint;
    - else, on a source whose seeks are cheap, one ``SEEK_END``, on a fresh handle for
      a path and with the position restored for a stream. A block device is the path
      that needs it: it has no ``stat`` size, and the codec opens the path itself, so
      nothing would count the bytes it reads;
    - else the bytes the codec has taken, judged live as for ``open_archive`` on a
      pipe: the furthest offset reached on a source whose seek may re-decode or that
      refuses ``SEEK_END``, and the bytes pulled from a pipe.
    """
    if limits.max_ratio is None:
        return
    # Imported here: the guard module imports reader-side modules at load.
    from archivey.internal.bomb_tracker import DecodeRatioGuard

    static_size: int | None = None
    consumed: Callable[[], int | None] | None = None
    if codec_input.seekable() or codec_input.seek_is_expensive:
        static_size = codec_input.size_hint
    if static_size is None and codec_input.seekable():
        if codec_input.seek_is_expensive:
            # A seek to the end could decode a whole member; count what the codec
            # reads from this source instead (it reads this source: only a path goes
            # to the codec as a path, and a path is never an expensive seek).
            consumed = lambda: codec_input.bytes_reached  # noqa: E731
        else:
            static_size = _seek_end_length(codec_input)
            if static_size is None:
                # Refused SEEK_END. A regular file or a block device answers it, so a
                # path does not get here, where this count would see nothing.
                consumed = lambda: codec_input.bytes_reached  # noqa: E731
    elif static_size is None:
        consumed = lambda: codec_input.bytes_pulled  # noqa: E731
    stream._hold_inner(
        lambda inner: DecodeRatioGuard(
            inner,
            limits=limits,
            static_size=static_size,
            consumed=consumed,
            holds_errors=False,
            counted="the stream decoded",
        )
    )


def _seek_end_length(source: ArchiveSource) -> int | None:
    """The absolute end offset of a source whose seeks are cheap, or ``None`` when it
    refuses the seek. A path is measured on a handle of its own; a stream's position
    is restored, since the codec may already be reading it. A seek back that fails
    raises: the codec would read on from the end."""
    if source.path is not None:
        try:
            with open(source.path, "rb") as f:
                return f.seek(0, io.SEEK_END)
        except OSError:
            return None
    pos = source.tell()
    try:
        return source.seek(0, io.SEEK_END)
    except OSError:
        return None
    finally:
        put_back(source, pos)


def _resolve_stream_format(
    format: StreamFormat | ArchiveFormat | None,
    open_source: ArchiveSource,
    collector: DiagnosticCollector,
    config: ArchiveyConfig,
) -> tuple[ArchiveFormat, StreamFormat, FormatProvenance]:
    """Map open_stream's ``format=`` argument (or auto-detect) to the format the source
    is, the StreamFormat to decode, and what chose them.

    Only ``None`` reaches the detection branch below: ``open_stream`` has already
    converted a string spelling and refused a value of neither format type
    (``coerce_stream_or_archive_format``), so falling through here means the caller
    asked for auto-detection.
    """
    if isinstance(format, StreamFormat):
        given = ArchiveFormat(ContainerFormat.RAW_STREAM, format)
        return given, format, _format_provenance(None, given, None)
    if isinstance(format, ArchiveFormat):
        # An UNKNOWN container never reaches here: open_stream refuses it before any I/O.
        outer = outer_stream_format(format)
        if outer is None:
            raise _UsageValueError(
                f"open_stream does not accept container format {format!r}; "
                "pass a StreamFormat, a raw-stream ArchiveFormat "
                "(e.g. ArchiveFormat.GZ) or a compressed tar, or use open_archive."
            )
        return format, outer, _format_provenance(None, format, None)

    # The invariant the docstring states, enforced rather than described: without it a
    # future caller of this private helper would auto-detect a value it was handed,
    # which is the silent fall-through this function's boundary check exists to close.
    assert format is None, f"unvalidated format argument reached detection: {format!r}"

    # The caller says the source is a compressed stream, so a probe answers only which
    # codec it is, never whether it is an archive: every probe runs, whatever its name.
    if not config.always_probe_content:
        config = replace(config, always_probe_content=True)
    detected = detect_format_into(open_source, config=config, collector=collector)
    outer = outer_stream_format(detected.format)
    if outer is None:
        # Detection found a container, not a compressed stream: to open_stream that is
        # the same answer as finding nothing it can open.
        raise FormatDetectionError(
            "Not a single-file compressed stream. Use open_archive for archive "
            "containers.",
            source_format=detected.format,
        )
    return detected.format, outer, _format_provenance(None, None, detected)
