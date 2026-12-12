from typing import Literal, TypedDict


class Issue(TypedDict):
    stage: str
    code: str


class Format(TypedDict):
    container: str
    stream: str


class Metadata(TypedDict):
    size: int | None
    compressed_size: int | None
    modified: str | None
    mode: int | None
    link_target: str | None
    link_target_unrecorded: bool
    encrypted: bool
    compression: list[str]
    checksums: dict[str, str]


class Content(TypedDict):
    status: Literal["read", "failed", "unavailable", "not_applicable"]
    bytes_read: int | None
    sha256: str | None
    verified: str
    verifiable: str


class Member(TypedDict):
    occurrence: int
    name: str
    raw_name_hex: str | None
    type: str
    current: bool | None
    metadata_final: bool
    metadata: Metadata
    content: Content
    diagnostics: list[str]
    issues: list[Issue]
    nested: "Nested | None"


class Nested(TypedDict):
    status: Literal["ordinary", "scanned", "failed", "depth_limit", "size_limit", "uncertain"]
    inventory: "Inventory | None"


class Inventory(TypedDict):
    schema_version: Literal[1]
    kind: Literal["archive-inventory"]
    status: Literal["complete", "incomplete", "failed", "interrupted"]
    listing: Literal["complete", "incomplete", "unavailable"]
    format: Format | None
    recursive_depth: int | None
    diagnostics: dict[str, int]
    issues: list[Issue]
    members: list[Member]
