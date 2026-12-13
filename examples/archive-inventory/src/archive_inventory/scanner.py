"""Archive traversal and inventory construction using Archivey's public API."""

from __future__ import annotations

import base64
import hashlib
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, cast

import archivey
from archivey import (
    ArchiveMember,
    ArchiveReader,
    ArchiveyConfig,
    ArchiveyError,
    Diagnostic,
    ForwardArchiveReader,
    MemberType,
    PackageNotInstalledError,
    open_archive,
)
from archivey.cost import StreamCapability
from archivey.exceptions import FormatDetectionError, StreamNotSeekableError
from archivey.types import Verification

from archive_inventory.schema import (
    SCHEMA_VERSION,
    ArchiveMetadata,
    CompletenessInfo,
    DiagnosticRecord,
    EntryRecord,
    ErrorRecord,
    Inventory,
    InventorySummary,
    LocationStep,
    NestedStatus,
    ObservedData,
    ReadStatus,
    ReportedMetadata,
    ScanStatus,
)

DEFAULT_CHUNK_SIZE = 65536


@dataclass(frozen=True)
class ScanOptions:
    """Configuration for scanning an archive into an Inventory."""

    hash_files: bool = True
    streaming: bool = False
    pipe: bool = False
    stage_non_seekable: bool = False
    recursive: bool = False
    max_depth: int = 3
    password: str | None = None
    format: str | None = None
    chunk_size: int = DEFAULT_CHUNK_SIZE
    config: ArchiveyConfig | None = None


def _error_record(exc: BaseException, *, member_name: str | None = None) -> ErrorRecord:
    missing: tuple[str, ...] = ()
    if isinstance(exc, PackageNotInstalledError):
        missing = tuple(str(m) for m in getattr(exc, "missing", ()))
    err_member = member_name
    if err_member is None and isinstance(exc, ArchiveyError):
        err_member = exc.member_name
    return ErrorRecord(
        kind=type(exc).__name__,
        message=str(exc),
        member_name=err_member,
        missing_components=missing,
    )


def _diagnostic_record(diag: Diagnostic) -> DiagnosticRecord:
    ctx_member = getattr(diag.context, "member_name", None)
    return DiagnosticRecord(
        code=str(diag.code.value if hasattr(diag.code, "value") else diag.code),
        message=diag.message,
        member_name=ctx_member if isinstance(ctx_member, str) else None,
    )


def _reported_from_member(member: ArchiveMember) -> ReportedMetadata:
    mod_utc = member.modified_utc()
    archive_hashes = {
        (alg.value if hasattr(alg, "value") else str(alg)): digest.hex()
        for alg, digest in member.hashes.items()
    }
    compression = tuple(
        (c.value if hasattr(c, "value") else str(c)) for c in member.compression
    )
    create_sys = (
        member.create_system.name
        if member.create_system is not None
        else None
    )
    return ReportedMetadata(
        size=member.size,
        compressed_size=member.compressed_size,
        modified_utc=mod_utc.isoformat() if mod_utc is not None else None,
        mode=member.mode,
        uid=member.uid,
        gid=member.gid,
        uname=member.uname,
        gname=member.gname,
        link_target=member.link_target,
        link_target_unrecorded=member.link_target_unrecorded,
        is_encrypted=member.is_encrypted,
        is_sparse=member.is_sparse,
        compression=compression,
        archive_hashes=archive_hashes,
        comment=member.comment,
        create_system=create_sys,
        windows_attrs=member.windows_attrs,
        name_encoding=member.name_encoding,
    )


def _raw_name_b64(member: ArchiveMember) -> str | None:
    if member.raw_name is None:
        return None
    try:
        if member.raw_name.decode("utf-8") == member.name:
            return None
    except UnicodeDecodeError:
        pass
    return base64.b64encode(member.raw_name).decode("ascii")


def _archive_metadata_from_reader(reader: ForwardArchiveReader) -> ArchiveMetadata:
    info = reader.info
    fmt = reader.format
    cost = reader.cost
    container = fmt.container.value if hasattr(fmt.container, "value") else str(fmt.container)
    stream = fmt.stream.value if hasattr(fmt.stream, "value") else str(fmt.stream)
    return ArchiveMetadata(
        container_format=container,
        stream_format=stream,
        format_display=fmt.display_name,
        format_version=info.format_version,
        is_solid=info.is_solid,
        is_encrypted=info.is_encrypted,
        is_multivolume=info.is_multivolume,
        reported_member_count=info.member_count,
        comment=info.comment,
        listing_cost=cost.listing_cost.value,
        access_cost=cost.access_cost.value,
        stream_capability=cost.stream_capability.value,
    )


def _verification_label(level: Verification | None) -> str | None:
    if level is None:
        return None
    return level.name.lower()


def _compute_summary(entries: tuple[EntryRecord, ...]) -> InventorySummary:
    total = len(entries)
    current = sum(1 for e in entries if e.is_current)
    duplicates = total - current
    regular_files = sum(1 for e in entries if e.member_type == MemberType.FILE.value)
    directories = sum(1 for e in entries if e.member_type == MemberType.DIRECTORY.value)
    symlinks = sum(1 for e in entries if e.member_type == MemberType.SYMLINK.value)
    hardlinks = sum(1 for e in entries if e.member_type == MemberType.HARDLINK.value)
    other_entries = total - regular_files - directories - symlinks - hardlinks
    hashed_files = sum(
        1
        for e in entries
        if e.member_type == MemberType.FILE.value
        and e.observed.read_status == "ok"
        and e.observed.sha256 is not None
    )
    unreadable_files = sum(
        1
        for e in entries
        if e.member_type == MemberType.FILE.value
        and e.observed.read_status in ("error", "unreadable")
    )
    total_observed_bytes = sum(
        e.observed.bytes_read or 0
        for e in entries
        if e.observed.read_status == "ok"
    )
    nested_scanned = sum(1 for e in entries if e.nested_status == "scanned")
    nested_incomplete = sum(
        1
        for e in entries
        if e.nested_status in ("detected_unreadable", "max_depth_reached", "error", "skipped_non_seekable")
        or (e.nested_inventory is not None and not e.nested_inventory.completeness.complete)
    )
    return InventorySummary(
        total_entries=total,
        current_entries=current,
        duplicate_entries=duplicates,
        regular_files=regular_files,
        directories=directories,
        symlinks=symlinks,
        hardlinks=hardlinks,
        other_entries=other_entries,
        hashed_files=hashed_files,
        unreadable_files=unreadable_files,
        total_observed_bytes=total_observed_bytes,
        nested_archives_scanned=nested_scanned,
        nested_archives_incomplete=nested_incomplete,
    )


def _error_inventory(
    exc: BaseException,
    *,
    archive: ArchiveMetadata | None = None,
    limitations: tuple[str, ...] = (),
) -> Inventory:
    return Inventory(
        schema_version=SCHEMA_VERSION,
        archive=archive or ArchiveMetadata(),
        completeness=CompletenessInfo(
            status="error",
            complete=False,
            listing_complete=False,
            all_files_hashed=False,
            nested_complete=False,
            error=_error_record(exc),
            limitations=limitations,
        ),
        summary=_compute_summary(()),
        entries=(),
    )


@dataclass
class _PendingEntry:
    occurrence_index: int
    member: ArchiveMember
    read_status: ReadStatus
    bytes_read: int | None
    sha256: str | None
    error: ErrorRecord | None
    stream_verified: Verification | None
    stream_verifiable: Verification | None


def _is_non_seekable_stream(source: str | Path | BinaryIO) -> bool:
    if isinstance(source, (str, Path)):
        return False
    try:
        return not source.seekable()
    except (OSError, AttributeError):
        return True


def scan_archive(
    source: str | Path | BinaryIO,
    *,
    options: ScanOptions | None = None,
    on_progress: Callable[[int, str], None] | None = None,
) -> Inventory:
    """Scan an archive from a path or binary stream into a deterministic Inventory."""
    opts = options or ScanOptions()
    effective_pipe = opts.pipe
    if _is_non_seekable_stream(source):
        if opts.stage_non_seekable:
            # Explicit, opt-in staging to a temporary file when the user requests it.
            with tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024) as spooled:
                stream_in = cast(BinaryIO, source)
                while True:
                    chunk = stream_in.read(opts.chunk_size)
                    if not chunk:
                        break
                    spooled.write(chunk)
                spooled.seek(0)
                return _scan_opened_source(
                    cast(BinaryIO, spooled),
                    opts=opts,
                    effective_pipe=False,
                    parent_reader=None,
                    container_path=(),
                    depth=0,
                    extra_limitations=[],
                    on_progress=on_progress,
                )
        effective_pipe = True

    return _scan_opened_source(
        source,
        opts=opts,
        effective_pipe=effective_pipe,
        parent_reader=None,
        container_path=(),
        depth=0,
        extra_limitations=[],
        on_progress=on_progress,
    )


def _scan_opened_source(
    source: str | Path | BinaryIO,
    *,
    opts: ScanOptions,
    effective_pipe: bool,
    parent_reader: ForwardArchiveReader | None,
    container_path: tuple[LocationStep, ...],
    depth: int,
    extra_limitations: list[str],
    on_progress: Callable[[int, str], None] | None,
) -> Inventory:
    effective_streaming = opts.streaming or effective_pipe
    need_seekable_members = opts.recursive and not effective_streaming and depth < opts.max_depth

    try:
        reader = open_archive(
            source,
            format=opts.format if depth == 0 else None,
            streaming=effective_streaming,
            pipe=effective_pipe,
            seekable_members=need_seekable_members,
            password=opts.password,
            config=opts.config,
            parent=parent_reader,
        )
    except StreamNotSeekableError as exc:
        lims = tuple(
            extra_limitations
            + ["Non-seekable source cannot be opened for this format without --stage."]
        )
        return _error_inventory(exc, limitations=lims)
    except (ArchiveyError, OSError) as exc:
        return _error_inventory(exc, limitations=tuple(extra_limitations))

    with reader:
        return _scan_reader(
            reader,
            opts=opts,
            effective_streaming=effective_streaming,
            container_path=container_path,
            depth=depth,
            extra_limitations=extra_limitations,
            on_progress=on_progress,
        )


def _scan_reader(
    reader: ForwardArchiveReader,
    *,
    opts: ScanOptions,
    effective_streaming: bool,
    container_path: tuple[LocationStep, ...],
    depth: int,
    extra_limitations: list[str],
    on_progress: Callable[[int, str], None] | None,
) -> Inventory:
    archive_meta = _archive_metadata_from_reader(reader)
    pending: list[_PendingEntry] = []
    listing_complete = True
    structure_error: ErrorRecord | None = None
    limitations = list(extra_limitations)

    try:
        with reader.stream_members() as member_pass:
            for idx, (member, stream) in enumerate(member_pass):
                if on_progress is not None and depth == 0:
                    on_progress(idx + 1, member.name)

                if not member.is_file:
                    pending.append(
                        _PendingEntry(
                            occurrence_index=idx,
                            member=member,
                            read_status="not_applicable",
                            bytes_read=None,
                            sha256=None,
                            error=None,
                            stream_verified=None,
                            stream_verifiable=None,
                        )
                    )
                    continue

                if not opts.hash_files:
                    pending.append(
                        _PendingEntry(
                            occurrence_index=idx,
                            member=member,
                            read_status="skipped",
                            bytes_read=None,
                            sha256=None,
                            error=None,
                            stream_verified=None,
                            stream_verifiable=None,
                        )
                    )
                    continue

                if stream is None:
                    pending.append(
                        _PendingEntry(
                            occurrence_index=idx,
                            member=member,
                            read_status="unreadable",
                            bytes_read=None,
                            sha256=None,
                            error=ErrorRecord(
                                kind="MissingStream",
                                message="Archivey did not yield a readable stream for this file.",
                                member_name=member.name,
                            ),
                            stream_verified=None,
                            stream_verifiable=None,
                        )
                    )
                    continue

                hasher = hashlib.sha256()
                bytes_read = 0
                read_err: ErrorRecord | None = None
                try:
                    while True:
                        chunk = stream.read(opts.chunk_size)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        bytes_read += len(chunk)
                except (ArchiveyError, OSError) as exc:
                    read_err = _error_record(exc, member_name=member.name)

                s_verified = getattr(stream, "verified", None)
                s_verifiable = getattr(stream, "verifiable", None)

                pending.append(
                    _PendingEntry(
                        occurrence_index=idx,
                        member=member,
                        read_status="error" if read_err is not None else "ok",
                        bytes_read=bytes_read,
                        sha256=None if read_err is not None else hasher.hexdigest(),
                        error=read_err,
                        stream_verified=s_verified,
                        stream_verifiable=s_verifiable,
                    )
                )
    except KeyboardInterrupt as exc:
        listing_complete = False
        structure_error = ErrorRecord(
            kind="KeyboardInterrupt",
            message="Scan interrupted by user.",
        )
        limitations.append("Scan was interrupted before reaching end of archive.")
        _ = exc
    except (ArchiveyError, OSError) as exc:
        listing_complete = False
        structure_error = _error_record(exc)

    # Nested archive scanning (only after stream_members() releases the reader lock).
    nested_results: dict[int, tuple[NestedStatus, Inventory | None]] = {}
    nested_complete = True

    if opts.recursive:
        if effective_streaming or reader.cost.stream_capability != StreamCapability.SEEKABLE:
            nested_complete = False
            limitations.append(
                "Recursive scanning is skipped on streaming/pipe readers; pass --stage or use a seekable source."
            )
            for p in pending:
                if p.member.is_file and p.read_status == "ok" and (p.bytes_read or 0) > 0:
                    nested_results[p.occurrence_index] = ("skipped_non_seekable", None)
        else:
            ra_reader = cast(ArchiveReader, reader)
            for p in pending:
                if not p.member.is_file or p.read_status != "ok" or (p.bytes_read or 0) == 0:
                    continue
                n_status, n_inv = _try_scan_nested(
                    ra_reader,
                    p,
                    opts=opts,
                    container_path=container_path,
                    depth=depth,
                    on_progress=on_progress,
                )
                if n_status != "none":
                    nested_results[p.occurrence_index] = (n_status, n_inv)
                    if n_status != "scanned" or (
                        n_inv is not None and not n_inv.completeness.complete
                    ):
                        nested_complete = False

    # Finalize entries AFTER the pass ends so late-bound fields (is_current, size,
    # verified, verifiable, diagnostics) reflect their settled values.
    entries: list[EntryRecord] = []
    for p in pending:
        m = p.member
        eff_verified = m.verified
        if p.stream_verified is not None and p.stream_verified > eff_verified:
            eff_verified = p.stream_verified
        eff_verifiable = m.verifiable
        if p.stream_verifiable is not None:
            eff_verifiable = p.stream_verifiable

        checksum_verified: bool | None
        if not m.is_file:
            checksum_verified = None
        elif eff_verifiable == Verification.CHECKSUM:
            checksum_verified = eff_verified == Verification.CHECKSUM
        else:
            checksum_verified = False

        observed = ObservedData(
            read_status=p.read_status,
            bytes_read=p.bytes_read,
            sha256=p.sha256,
            verified=_verification_label(eff_verified) if m.is_file else None,
            verifiable=_verification_label(eff_verifiable) if m.is_file else None,
            archive_checksum_verified=checksum_verified,
            error=p.error,
        )

        n_status, n_inv = nested_results.get(p.occurrence_index, ("none", None))
        entries.append(
            EntryRecord(
                occurrence_index=p.occurrence_index,
                name=m.name,
                member_type=m.type.value,
                is_current=m.is_current,
                is_current_final=m.member_state_final,
                reported=_reported_from_member(m),
                observed=observed,
                container_path=container_path,
                raw_name_b64=_raw_name_b64(m),
                diagnostics=tuple(_diagnostic_record(d) for d in m.diagnostics),
                nested_status=n_status,
                nested_inventory=n_inv,
            )
        )

    entries_tuple = tuple(entries)
    summary = _compute_summary(entries_tuple)
    all_files_hashed = opts.hash_files and (summary.unreadable_files == 0)
    if not opts.hash_files:
        limitations.append("File content hashing was disabled (--no-hash).")

    diag_summary = reader.diagnostics
    archive_diags = tuple(_diagnostic_record(d) for d in diag_summary.retained)

    complete = listing_complete and all_files_hashed and nested_complete
    if complete:
        status: ScanStatus = "complete"
    elif entries_tuple or structure_error is None:
        status = "partial"
    else:
        status = "error"

    return Inventory(
        schema_version=SCHEMA_VERSION,
        archive=archive_meta,
        completeness=CompletenessInfo(
            status=status,
            complete=complete,
            listing_complete=listing_complete,
            all_files_hashed=all_files_hashed,
            nested_complete=nested_complete,
            error=structure_error,
            limitations=tuple(limitations),
        ),
        summary=summary,
        entries=entries_tuple,
        diagnostics=archive_diags,
        diagnostics_dropped=diag_summary.dropped_count,
    )


def _try_scan_nested(
    parent_reader: ArchiveReader,
    pending_entry: _PendingEntry,
    *,
    opts: ScanOptions,
    container_path: tuple[LocationStep, ...],
    depth: int,
    on_progress: Callable[[int, str], None] | None,
) -> tuple[NestedStatus, Inventory | None]:
    member = pending_entry.member
    try:
        child_stream = parent_reader.open(member)
    except (ArchiveyError, OSError) as exc:
        return ("error", _error_inventory(exc))

    with child_stream:
        try:
            fmt_info = archivey.detect_format(child_stream, config=opts.config)
        except FormatDetectionError:
            return ("none", None)
        except (ArchiveyError, OSError) as exc:
            return ("detected_unreadable", _error_inventory(exc))

        # Format was recognized!
        if depth >= opts.max_depth:
            return ("max_depth_reached", None)

        # Rewind stream before opening as nested archive.
        if child_stream.seekable():
            child_stream.seek(0)
        else:
            return (
                "skipped_non_seekable",
                _error_inventory(
                    StreamNotSeekableError(
                        f"Nested member {member.name!r} ({fmt_info.format.display_name}) is not seekable."
                    )
                ),
            )

        child_path = container_path + (
            LocationStep(
                member_name=member.name,
                occurrence_index=pending_entry.occurrence_index,
            ),
        )
        nested_inv = _scan_opened_source(
            child_stream,
            opts=opts,
            effective_pipe=False,
            parent_reader=parent_reader,
            container_path=child_path,
            depth=depth + 1,
            extra_limitations=[],
            on_progress=on_progress,
        )
        if nested_inv.completeness.status == "error":
            return ("detected_unreadable", nested_inv)
        return ("scanned", nested_inv)
