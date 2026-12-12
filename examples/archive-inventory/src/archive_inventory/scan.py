import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

import archivey as ay

from .model import Inventory, Issue, Member

CHUNK = 1 << 20


@dataclass
class Read:
    count: int = 0
    digest: str | None = None
    issues: list[Issue] = field(default_factory=list)


def issue(stage: str, error: BaseException) -> Issue:
    return {"stage": stage, "code": type(error).__name__}


def consume(stream: BinaryIO, result: Read) -> None:
    digest = hashlib.sha256()
    while chunk := stream.read(CHUNK):
        digest.update(chunk)
        result.count += len(chunk)
    result.digest = digest.hexdigest()


def row(member: ay.ArchiveMember, index: int, read: Read | None) -> Member:
    is_file = member.is_file
    sha256 = read.digest if is_file and read else None
    return {
        "occurrence": index,
        "name": member.name,
        "raw_name_hex": member.raw_name.hex() if member.raw_name is not None else None,
        "type": member.type.name.lower(),
        "current": member.is_current if member.member_state_final else None,
        "metadata_final": member.member_state_final,
        "metadata": {
            "size": member.size,
            "compressed_size": member.compressed_size,
            "modified": member.modified.isoformat() if member.modified is not None else None,
            "mode": member.mode,
            "link_target": member.link_target,
            "link_target_unrecorded": member.link_target_unrecorded,
            "encrypted": member.is_encrypted,
            "compression": [method.algo.name.lower() for method in member.compression],
            "checksums": {algorithm.name.lower(): value.hex() for algorithm, value in member.hashes.items()},
        },
        "content": {
            "status": (
                "not_applicable" if not is_file else "unavailable" if read is None
                else "read" if sha256 is not None else "failed"
            ),
            "bytes_read": read.count if is_file and read else None,
            "sha256": sha256,
            "verified": member.verified.name.lower(),
            "verifiable": member.verifiable.name.lower(),
        },
        "diagnostics": [d.code.name.lower() for d in member.diagnostics],
        "issues": read.issues if read else [],
        "nested": None,
    }


def scan(source: Path | BinaryIO) -> Inventory:
    inventory: Inventory = {
        "schema_version": 1, "kind": "archive-inventory", "status": "failed",
        "listing": "unavailable", "format": None, "recursive_depth": None,
        "diagnostics": {}, "issues": [], "members": [],
    }
    observed: dict[int, tuple[ay.ArchiveMember, Read | None]] = {}
    pipe = not isinstance(source, Path) and not source.seekable()
    try:
        with ay.open_archive(source, streaming=True, pipe=pipe) as reader:
            inventory["format"] = {
                "container": reader.format.container.name.lower(),
                "stream": reader.format.stream.name.lower(),
            }
            inventory["listing"] = "incomplete"
            try:
                with reader.stream_members() as entries:
                    for member, stream in entries:
                        read = Read() if stream is not None else None
                        observed[member.member_id] = member, read
                        if stream is not None and read is not None:
                            try:
                                consume(stream, read)
                            except (ay.ArchiveyError, OSError) as error:
                                read.issues.append(issue("read", error))
                inventory["listing"] = "complete"
            except (ay.ArchiveyError, OSError) as error:
                inventory["issues"].append(issue("list", error))
            except KeyboardInterrupt as error:
                inventory["issues"].append(issue("list", error))
                inventory["status"] = "interrupted"
            report = reader.members_report_if_available()
            members = report.members if report is not None else tuple(m for m, _ in observed.values())
            for index, member in enumerate(members):
                record = observed.get(member.member_id)
                inventory["members"].append(row(member, index, record[1] if record else None))
            inventory["diagnostics"] = {
                code.name.lower(): count for code, count in reader.diagnostics.counts.items()
            }
            if inventory["status"] != "interrupted":
                incomplete = inventory["listing"] != "complete" or any(
                    m["issues"] or m["content"]["status"] in {"failed", "unavailable"}
                    for m in inventory["members"]
                )
                inventory["status"] = "incomplete" if incomplete else "complete"
    except (ay.ArchiveyError, OSError) as error:
        inventory["issues"].append(issue("open", error))
    except KeyboardInterrupt as error:
        inventory["issues"].append(issue("open", error))
        inventory["status"] = "interrupted"
    return inventory
