"""Versioned, deterministic JSON schema for archive inventories."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

SCHEMA_VERSION = "1.0"

ScanStatus = Literal["complete", "partial", "error"]
ReadStatus = Literal[
    "ok",
    "error",
    "not_applicable",
    "skipped",
    "unreadable",
]
NestedStatus = Literal[
    "none",
    "scanned",
    "detected_unreadable",
    "max_depth_reached",
    "error",
    "skipped_non_seekable",
]


@dataclass(frozen=True)
class ErrorRecord:
    """Structured error information for archive or member failures."""

    kind: str
    message: str
    member_name: str | None = None
    missing_components: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "kind": self.kind,
            "message": self.message,
        }
        if self.member_name is not None:
            data["member_name"] = self.member_name
        if self.missing_components:
            data["missing_components"] = list(self.missing_components)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ErrorRecord:
        return cls(
            kind=str(data["kind"]),
            message=str(data["message"]),
            member_name=data.get("member_name"),
            missing_components=tuple(data.get("missing_components", ())),
        )


@dataclass(frozen=True)
class DiagnosticRecord:
    """Deterministic representation of an Archivey diagnostic."""

    code: str
    message: str
    member_name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.member_name is not None:
            data["member_name"] = self.member_name
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DiagnosticRecord:
        return cls(
            code=str(data["code"]),
            message=str(data["message"]),
            member_name=data.get("member_name"),
        )


@dataclass(frozen=True)
class LocationStep:
    """One step in an unambiguous nested archive path."""

    member_name: str
    occurrence_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_name": self.member_name,
            "occurrence_index": self.occurrence_index,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LocationStep:
        return cls(
            member_name=str(data["member_name"]),
            occurrence_index=int(data["occurrence_index"]),
        )


@dataclass(frozen=True)
class ReportedMetadata:
    """Metadata reported by the archive headers (may be absent or unverified)."""

    size: int | None = None
    compressed_size: int | None = None
    modified_utc: str | None = None
    mode: int | None = None
    uid: int | None = None
    gid: int | None = None
    uname: str | None = None
    gname: str | None = None
    link_target: str | None = None
    link_target_unrecorded: bool = False
    is_encrypted: bool = False
    is_sparse: bool = False
    compression: tuple[str, ...] = ()
    archive_hashes: dict[str, str] = field(default_factory=dict)
    comment: str | None = None
    create_system: str | None = None
    windows_attrs: int | None = None
    name_encoding: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "size": self.size,
            "compressed_size": self.compressed_size,
            "modified_utc": self.modified_utc,
            "mode": self.mode,
            "uid": self.uid,
            "gid": self.gid,
            "uname": self.uname,
            "gname": self.gname,
            "link_target": self.link_target,
            "link_target_unrecorded": self.link_target_unrecorded,
            "is_encrypted": self.is_encrypted,
            "is_sparse": self.is_sparse,
            "compression": list(self.compression),
            "archive_hashes": dict(sorted(self.archive_hashes.items())),
            "comment": self.comment,
            "create_system": self.create_system,
            "windows_attrs": self.windows_attrs,
            "name_encoding": self.name_encoding,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReportedMetadata:
        return cls(
            size=data.get("size"),
            compressed_size=data.get("compressed_size"),
            modified_utc=data.get("modified_utc"),
            mode=data.get("mode"),
            uid=data.get("uid"),
            gid=data.get("gid"),
            uname=data.get("uname"),
            gname=data.get("gname"),
            link_target=data.get("link_target"),
            link_target_unrecorded=bool(data.get("link_target_unrecorded", False)),
            is_encrypted=bool(data.get("is_encrypted", False)),
            is_sparse=bool(data.get("is_sparse", False)),
            compression=tuple(data.get("compression", ())),
            archive_hashes=dict(data.get("archive_hashes", {})),
            comment=data.get("comment"),
            create_system=data.get("create_system"),
            windows_attrs=data.get("windows_attrs"),
            name_encoding=data.get("name_encoding"),
        )


@dataclass(frozen=True)
class ObservedData:
    """Facts established by actually reading member bytes.

    Clearly separates our independently computed SHA-256 from whether Archivey
    verified an archive-provided checksum.
    """

    read_status: ReadStatus
    bytes_read: int | None = None
    sha256: str | None = None
    verified: str | None = None
    verifiable: str | None = None
    archive_checksum_verified: bool | None = None
    error: ErrorRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "read_status": self.read_status,
            "bytes_read": self.bytes_read,
            "sha256": self.sha256,
            "verified": self.verified,
            "verifiable": self.verifiable,
            "archive_checksum_verified": self.archive_checksum_verified,
            "error": self.error.to_dict() if self.error is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObservedData:
        err = data.get("error")
        return cls(
            read_status=data["read_status"],
            bytes_read=data.get("bytes_read"),
            sha256=data.get("sha256"),
            verified=data.get("verified"),
            verifiable=data.get("verifiable"),
            archive_checksum_verified=data.get("archive_checksum_verified"),
            error=ErrorRecord.from_dict(err) if err is not None else None,
        )


@dataclass(frozen=True)
class EntryRecord:
    """One member occurrence in an archive (or nested archive)."""

    occurrence_index: int
    name: str
    member_type: str
    is_current: bool
    is_current_final: bool
    reported: ReportedMetadata
    observed: ObservedData
    container_path: tuple[LocationStep, ...] = ()
    raw_name_b64: str | None = None
    diagnostics: tuple[DiagnosticRecord, ...] = ()
    nested_status: NestedStatus = "none"
    nested_inventory: Inventory | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "occurrence_index": self.occurrence_index,
            "name": self.name,
            "member_type": self.member_type,
            "is_current": self.is_current,
            "is_current_final": self.is_current_final,
            "reported": self.reported.to_dict(),
            "observed": self.observed.to_dict(),
            "diagnostics": [d.to_dict() for d in self.diagnostics],
        }
        if self.container_path:
            data["container_path"] = [step.to_dict() for step in self.container_path]
        if self.raw_name_b64 is not None:
            data["raw_name_b64"] = self.raw_name_b64
        if self.nested_status != "none" or self.nested_inventory is not None:
            data["nested_status"] = self.nested_status
            if self.nested_inventory is not None:
                data["nested_inventory"] = self.nested_inventory.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EntryRecord:
        nested = data.get("nested_inventory")
        return cls(
            occurrence_index=int(data["occurrence_index"]),
            name=str(data["name"]),
            member_type=str(data["member_type"]),
            is_current=bool(data["is_current"]),
            is_current_final=bool(data["is_current_final"]),
            reported=ReportedMetadata.from_dict(data["reported"]),
            observed=ObservedData.from_dict(data["observed"]),
            container_path=tuple(
                LocationStep.from_dict(s) for s in data.get("container_path", ())
            ),
            raw_name_b64=data.get("raw_name_b64"),
            diagnostics=tuple(
                DiagnosticRecord.from_dict(d) for d in data.get("diagnostics", ())
            ),
            nested_status=data.get("nested_status", "none"),
            nested_inventory=Inventory.from_dict(nested) if nested is not None else None,
        )


@dataclass(frozen=True)
class ArchiveMetadata:
    """Format and structural metadata reported for the archive container."""

    container_format: str | None = None
    stream_format: str | None = None
    format_display: str | None = None
    format_version: str | None = None
    is_solid: bool | None = None
    is_encrypted: bool | None = None
    is_multivolume: bool | None = None
    reported_member_count: int | None = None
    comment: str | None = None
    listing_cost: str | None = None
    access_cost: str | None = None
    stream_capability: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArchiveMetadata:
        return cls(
            container_format=data.get("container_format"),
            stream_format=data.get("stream_format"),
            format_display=data.get("format_display"),
            format_version=data.get("format_version"),
            is_solid=data.get("is_solid"),
            is_encrypted=data.get("is_encrypted"),
            is_multivolume=data.get("is_multivolume"),
            reported_member_count=data.get("reported_member_count"),
            comment=data.get("comment"),
            listing_cost=data.get("listing_cost"),
            access_cost=data.get("access_cost"),
            stream_capability=data.get("stream_capability"),
        )


@dataclass(frozen=True)
class CompletenessInfo:
    """Honesty record for whether the inventory is complete or limited."""

    status: ScanStatus
    complete: bool
    listing_complete: bool
    all_files_hashed: bool
    nested_complete: bool
    error: ErrorRecord | None = None
    limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "complete": self.complete,
            "listing_complete": self.listing_complete,
            "all_files_hashed": self.all_files_hashed,
            "nested_complete": self.nested_complete,
            "error": self.error.to_dict() if self.error is not None else None,
            "limitations": list(self.limitations),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CompletenessInfo:
        err = data.get("error")
        return cls(
            status=data["status"],
            complete=bool(data["complete"]),
            listing_complete=bool(data["listing_complete"]),
            all_files_hashed=bool(data["all_files_hashed"]),
            nested_complete=bool(data["nested_complete"]),
            error=ErrorRecord.from_dict(err) if err is not None else None,
            limitations=tuple(data.get("limitations", ())),
        )


@dataclass(frozen=True)
class InventorySummary:
    """Aggregate counts derived deterministically from entries."""

    total_entries: int
    current_entries: int
    duplicate_entries: int
    regular_files: int
    directories: int
    symlinks: int
    hardlinks: int
    other_entries: int
    hashed_files: int
    unreadable_files: int
    total_observed_bytes: int
    nested_archives_scanned: int
    nested_archives_incomplete: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InventorySummary:
        return cls(**{k: int(data[k]) for k in cls.__dataclass_fields__})


@dataclass(frozen=True)
class Inventory:
    """Top-level deterministic archive inventory document.

    Deliberately excludes machine-specific paths, hostnames, and wall-clock timestamps
    so that scanning the same archive bytes produces byte-identical JSON.
    """

    schema_version: str
    archive: ArchiveMetadata
    completeness: CompletenessInfo
    summary: InventorySummary
    entries: tuple[EntryRecord, ...]
    diagnostics: tuple[DiagnosticRecord, ...] = ()
    diagnostics_dropped: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "archive": self.archive.to_dict(),
            "completeness": self.completeness.to_dict(),
            "summary": self.summary.to_dict(),
            "entries": [entry.to_dict() for entry in self.entries],
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "diagnostics_dropped": self.diagnostics_dropped,
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Inventory:
        version = str(data.get("schema_version", ""))
        if version != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported inventory schema_version {version!r} (expected {SCHEMA_VERSION!r})"
            )
        return cls(
            schema_version=version,
            archive=ArchiveMetadata.from_dict(data["archive"]),
            completeness=CompletenessInfo.from_dict(data["completeness"]),
            summary=InventorySummary.from_dict(data["summary"]),
            entries=tuple(EntryRecord.from_dict(e) for e in data.get("entries", ())),
            diagnostics=tuple(
                DiagnosticRecord.from_dict(d) for d in data.get("diagnostics", ())
            ),
            diagnostics_dropped=int(data.get("diagnostics_dropped", 0)),
        )

    @classmethod
    def from_json(cls, text: str) -> Inventory:
        return cls.from_dict(json.loads(text))
