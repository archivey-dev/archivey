import hashlib
import io
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Literal

import archivey as ay

from .model import Format, Inventory, Issue, Member, Nested, SizeSource

CHUNK = 1 << 20

# These advisories undermine the member index or the reliability of a header.
# Keep their results, but avoid making definitive absence claims.
STRUCTURAL_DIAGNOSTICS = {
    "archive_eof_marker_missing",
    "archive_structure_inconsistent",
    "archive_unread_session",
    "extension_format_unconfirmed",
    "member_header_ambiguous",
    "member_header_damaged",
    "member_header_record_skipped",
    "member_local_header_differs",
}


@dataclass(frozen=True)
class ScanOptions:
    max_depth: int | None = None
    nested_bytes: int = 64 << 20
    format_hint: str | None = None


@dataclass
class Read:
    size_at_yield: int | None
    count: int = 0
    digest: str | None = None
    issues: list[Issue] = field(default_factory=list)
    nested: Nested | None = None


class NamedInput(io.BufferedIOBase):
    """Borrow a seekable spool, with the archive member name as a format hint."""

    def __init__(self, file: tempfile.SpooledTemporaryFile[bytes], name: str):
        self.file = file
        self.name = name

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.file.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self.file.seek(offset, whence)

    def read(self, size: int | None = -1) -> bytes:
        return self.file.read(-1 if size is None else size)

    def readinto(self, buffer: Any) -> int:
        return self.file.readinto(buffer)


def issue(stage: str, error: BaseException) -> Issue:
    value: Issue = {"stage": stage, "code": type(error).__name__}
    if isinstance(error, ay.PackageNotInstalledError):
        value["missing"] = [component.name for component in error.missing]
    if isinstance(error, ay.ArchiveyError) and error.format_unconfirmed:
        value["format_unconfirmed"] = True
    return value


def format_record(fmt: ay.ArchiveFormat) -> Format:
    return {"container": fmt.container.name.lower(), "stream": fmt.stream.name.lower()}


def consume(
    stream: BinaryIO,
    result: Read,
    capture: tempfile.SpooledTemporaryFile[bytes] | None,
    limit: int,
) -> None:
    digest = hashlib.sha256()
    while chunk := stream.read(CHUNK):
        if capture is not None and result.count < limit:
            capture.write(chunk[: limit - result.count])
        digest.update(chunk)
        result.count += len(chunk)
    result.digest = digest.hexdigest()


def nested_inventory(
    source: NamedInput,
    size: int,
    options: ScanOptions,
    depth: int,
    parent: ay.ForwardArchiveReader,
) -> Nested:
    source.seek(0)
    if size > options.nested_bytes or depth == options.max_depth:
        try:
            detected = ay.detect_format(source)
        except ay.FormatDetectionError:
            return {
                "status": "uncertain" if size > options.nested_bytes else "ordinary",
                "inventory": None,
            }
        except (ay.ArchiveyError, OSError):
            return {"status": "uncertain", "inventory": None}
        return {
            "status": "size_limit" if size > options.nested_bytes else "depth_limit",
            "inventory": None,
            "format": format_record(detected.format),
        }
    child = scan(source, options, parent=parent, depth=depth + 1)
    if child["status"] == "failed":
        failure = child["issues"][0]
        if failure["code"] == "FormatDetectionError":
            return {"status": "ordinary", "inventory": None}
        return {"status": "failed", "inventory": child}
    return {"status": "scanned", "inventory": child}


def read_member(
    reader: ay.ForwardArchiveReader,
    member: ay.ArchiveMember,
    stream: ay.ArchiveStream,
    result: Read,
    options: ScanOptions,
    depth: int,
) -> None:
    if options.max_depth is None or not member.is_file:
        consume(stream, result, None, 0)
        return
    with tempfile.SpooledTemporaryFile(max_size=CHUNK, mode="w+b") as capture:
        consume(stream, result, capture, options.nested_bytes)
        with NamedInput(capture, member.name) as source:
            result.nested = nested_inventory(
                source, result.count, options, depth, reader
            )


def row(
    member: ay.ArchiveMember,
    index: int,
    read: Read | None,
    state: Literal["listed", "unindexed", "unconfirmed"],
    raw_stream: bool,
    recursive: bool,
    type_known: bool,
) -> Member:
    is_file = member.is_file
    sha256 = read.digest if is_file and read and type_known else None
    if (
        is_file
        and read
        and (read.issues or (member.size is not None and read.count != member.size))
    ):
        if not read.issues and read.digest is not None:
            read.issues.append({"stage": "read", "code": "SizeMismatch"})
        sha256 = None
    size_source: SizeSource
    if not member.member_state_final or state == "unconfirmed":
        size_source = "provisional"
    elif member.size is None:
        size_source = "unavailable"
    elif raw_stream and read and read.size_at_yield is None:
        size_source = "read_inferred"
    else:
        size_source = "reported"
    nested = read.nested if read and is_file and sha256 is not None else None
    if is_file and recursive and nested is None:
        nested = {"status": "uncertain", "inventory": None}
    return {
        "occurrence": index,
        "listing_state": state,
        "name": member.name,
        "raw_name_hex": member.raw_name.hex() if member.raw_name is not None else None,
        "type": member.type.name.lower(),
        "current": member.is_current
        if state == "listed"
        else False
        if state == "unindexed"
        else None,
        "metadata_final": member.member_state_final and state == "listed",
        "metadata": {
            "size": member.size,
            "size_source": size_source,
            "compressed_size": member.compressed_size,
            "modified": member.modified.isoformat()
            if member.modified is not None
            else None,
            "mode": member.mode,
            "link_target": member.link_target,
            "link_target_unrecorded": member.link_target_unrecorded,
            "encrypted": member.is_encrypted,
            "compression": [method.algo.value for method in member.compression],
            "checksums": {
                algorithm.name.lower(): value.hex()
                for algorithm, value in member.hashes.items()
            },
        },
        "content": {
            "status": (
                "not_applicable"
                if not is_file
                else "failed"
                if read and read.issues
                else "read"
                if sha256 is not None
                else "unavailable"
            ),
            "bytes_read": read.count if is_file and read else None,
            "sha256": sha256,
            "verified": member.verified.name.lower(),
            "verifiable": member.verifiable.name.lower(),
        },
        "diagnostics": [d.code.name.lower() for d in member.diagnostics],
        "issues": read.issues if read else [],
        "nested": nested,
    }


def scan(
    source: Path | BinaryIO | NamedInput,
    options: ScanOptions = ScanOptions(),
    *,
    parent: ay.ForwardArchiveReader | None = None,
    depth: int = 0,
) -> Inventory:
    inventory: Inventory = {
        "schema_version": 1,
        "kind": "archive-inventory",
        "status": "failed",
        "listing": "unavailable",
        "format": None,
        "recursive_depth": None
        if options.max_depth is None
        else options.max_depth - depth,
        "diagnostics": {},
        "issues": [],
        "members": [],
    }
    observed: dict[int, tuple[ay.ArchiveMember, Read | None]] = {}
    opening_diagnostics: Counter[str] = Counter()

    def note(diagnostic: ay.Diagnostic) -> None:
        opening_diagnostics[diagnostic.code.name.lower()] += 1

    try:
        pipe = not isinstance(source, Path) and not source.seekable()
        with ay.open_archive(
            source,
            format=options.format_hint if parent is None else None,
            streaming=True,
            pipe=pipe,
            parent=parent,
            on_diagnostic=note,
        ) as reader:
            inventory["format"] = format_record(reader.format)
            inventory["listing"] = "incomplete"
            try:
                with reader.stream_members() as entries:
                    for member, stream in entries:
                        read = Read(member.size) if stream is not None else None
                        observed[member.member_id] = member, read
                        if stream is not None and read is not None:
                            try:
                                read_member(
                                    reader, member, stream, read, options, depth
                                )
                            except (ay.ArchiveyError, OSError) as error:
                                read.issues.append(issue("read", error))
                            child = read.nested["inventory"] if read.nested else None
                            if child is not None and child["status"] == "interrupted":
                                raise KeyboardInterrupt
                inventory["listing"] = "complete"
            except (ay.ArchiveyError, OSError) as error:
                inventory["issues"].append(issue("list", error))
            except KeyboardInterrupt as error:
                inventory["issues"].append(issue("list", error))
                inventory["status"] = "interrupted"
            finish(inventory, reader, observed, pipe, options.max_depth is not None)
    except (ay.ArchiveyError, OSError) as error:
        inventory["issues"].append(issue("open", error))
        inventory["diagnostics"] = dict(opening_diagnostics)
        if isinstance(error, ay.ArchiveyError) and error.source_format is not None:
            inventory["format"] = format_record(error.source_format)
    except KeyboardInterrupt as error:
        inventory["issues"].append(issue("open", error))
        inventory["diagnostics"] = dict(opening_diagnostics)
        inventory["status"] = "interrupted"
    return inventory


def finish(
    inventory: Inventory,
    reader: ay.ForwardArchiveReader,
    observed: dict[int, tuple[ay.ArchiveMember, Read | None]],
    pipe: bool,
    recursive: bool,
) -> None:
    inventory["diagnostics"] = {
        code.name.lower(): count for code, count in reader.diagnostics.counts.items()
    }
    report = reader.members_report_if_available()
    if (
        report is not None
        and report.error is not None
        and inventory["listing"] == "complete"
    ):
        inventory["issues"].append(issue("list", report.error))
        inventory["listing"] = "incomplete"
    if STRUCTURAL_DIAGNOSTICS.intersection(inventory["diagnostics"]):
        inventory["listing"] = "incomplete"

    listed = {m.member_id: m for m in report.members} if report is not None else {}
    if report is None and inventory["listing"] == "complete":
        inventory["issues"].append({"stage": "list", "code": "FinalListingUnavailable"})
        inventory["listing"] = "incomplete"

    # Keep the pass order, adding report-only rows if recovery discovered any.
    all_members = {**{key: m for key, (m, _) in observed.items()}, **listed}
    for index, (key, member) in enumerate(all_members.items()):
        state: Literal["listed", "unindexed", "unconfirmed"]
        if inventory["listing"] == "complete":
            state = "listed" if key in listed else "unindexed"
        else:
            state = "unconfirmed"
        # A ZIP pipe needs the index to confirm a provisional file's type.
        type_known = state != "unconfirmed" or not (
            pipe and reader.format == ay.ArchiveFormat.ZIP
        )
        read = observed[key][1] if key in observed else None
        inventory["members"].append(
            row(
                member,
                index,
                read,
                state,
                reader.format.container.name == "RAW_STREAM",
                recursive,
                type_known,
            )
        )

    if inventory["status"] != "interrupted":
        incomplete = inventory["listing"] != "complete" or any(
            incomplete_row(m)
            for m in inventory["members"]
            if m["listing_state"] != "unindexed"
        )
        inventory["status"] = "incomplete" if incomplete else "complete"


def incomplete_row(member: Member) -> bool:
    nested = member["nested"]
    if nested is not None and nested["status"] != "ordinary":
        child = nested["inventory"]
        if child is None or child["status"] != "complete":
            return True
    return bool(
        member["issues"]
        or (
            member["type"] in {"symlink", "hardlink"}
            and member["metadata"]["link_target"] is None
            and not member["metadata"]["link_target_unrecorded"]
        )
        or member["content"]["status"] in {"failed", "unavailable"}
        or (
            member["type"] == "file"
            and member["content"]["verified"] in {"none", "unlocked", "length"}
            and member["content"]["verifiable"] == "checksum"
        )
    )
