"""Deterministic comparison of archive inventories across formats and views."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from archive_inventory.schema import EntryRecord, Inventory

CompareMode = Literal["content", "full"]
CompareView = Literal["logical", "all"]
CompareStatus = Literal["equivalent", "different", "incomplete"]


@dataclass(frozen=True)
class CompareOptions:
    """Options controlling how two inventories are compared."""

    mode: CompareMode = "content"
    view: CompareView = "logical"
    detect_renames: bool = True
    timestamp_tolerance_seconds: float = 2.0
    ignore_missing_metadata: bool = True


@dataclass(frozen=True)
class RenameRecord:
    """A removed path and an added path sharing the same non-empty content hash."""

    old_name: str
    new_name: str
    sha256: str
    bytes_read: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_name": self.old_name,
            "new_name": self.new_name,
            "sha256": self.sha256,
            "bytes_read": self.bytes_read,
        }


@dataclass(frozen=True)
class MetadataDiff:
    """Field-level metadata differences for an entry whose content is unchanged."""

    name: str
    changed_fields: dict[str, tuple[Any, Any]]
    unavailable_fields: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "changed_fields": {
                k: {"left": v[0], "right": v[1]}
                for k, v in sorted(self.changed_fields.items())
            },
            "unavailable_fields": list(self.unavailable_fields),
        }


@dataclass(frozen=True)
class ChangeRecord:
    """A difference between corresponding entries in left and right inventories."""

    name: str
    kind: Literal[
        "content_changed",
        "type_changed",
        "link_target_changed",
        "uncertain",
    ]
    reason: str
    left_type: str
    right_type: str
    left_sha256: str | None = None
    right_sha256: str | None = None
    left_link_target: str | None = None
    right_link_target: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "reason": self.reason,
            "left_type": self.left_type,
            "right_type": self.right_type,
        }
        if self.left_sha256 is not None or self.right_sha256 is not None:
            data["left_sha256"] = self.left_sha256
            data["right_sha256"] = self.right_sha256
        if self.left_link_target is not None or self.right_link_target is not None:
            data["left_link_target"] = self.left_link_target
            data["right_link_target"] = self.right_link_target
        return data


@dataclass(frozen=True)
class ComparisonReport:
    """Structured result of comparing two inventories."""

    mode: CompareMode
    view: CompareView
    status: CompareStatus
    complete: bool
    equivalent: bool
    limitations: tuple[str, ...]
    added: tuple[str, ...]
    removed: tuple[str, ...]
    renamed: tuple[RenameRecord, ...]
    content_changed: tuple[ChangeRecord, ...]
    type_changed: tuple[ChangeRecord, ...]
    link_target_changed: tuple[ChangeRecord, ...]
    metadata_changed: tuple[MetadataDiff, ...]
    uncertain: tuple[ChangeRecord, ...]
    unchanged_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "view": self.view,
            "status": self.status,
            "complete": self.complete,
            "equivalent": self.equivalent,
            "limitations": list(self.limitations),
            "summary": {
                "added": len(self.added),
                "removed": len(self.removed),
                "renamed": len(self.renamed),
                "content_changed": len(self.content_changed),
                "type_changed": len(self.type_changed),
                "link_target_changed": len(self.link_target_changed),
                "metadata_changed": len(self.metadata_changed),
                "uncertain": len(self.uncertain),
                "unchanged": self.unchanged_count,
            },
            "added": list(self.added),
            "removed": list(self.removed),
            "renamed": [r.to_dict() for r in self.renamed],
            "content_changed": [c.to_dict() for c in self.content_changed],
            "type_changed": [c.to_dict() for c in self.type_changed],
            "link_target_changed": [c.to_dict() for c in self.link_target_changed],
            "metadata_changed": [m.to_dict() for m in self.metadata_changed],
            "uncertain": [u.to_dict() for u in self.uncertain],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)


def _normalize_dir_name(name: str) -> str:
    return name.rstrip("/")


def _ancestors_of(name: str) -> set[str]:
    clean = name.strip("/")
    parts = clean.split("/")
    ancestors: set[str] = set()
    for i in range(1, len(parts)):
        ancestors.add("/".join(parts[:i]))
    return ancestors


def _select_entries(
    inv: Inventory,
    *,
    view: CompareView,
    mode: CompareMode,
) -> dict[str, EntryRecord]:
    if view == "logical":
        selected = [e for e in inv.entries if e.is_current]
    else:
        selected = list(inv.entries)

    # In content mode, non-empty directories are implied by their descendants, and
    # an explicit root '.' directory (common in TAR) is always implicit. Empty
    # non-root directories are preserved because they cannot be inferred from children.
    if mode == "content":
        all_ancestors: set[str] = set()
        for e in selected:
            all_ancestors.update(_ancestors_of(e.name))
        filtered: list[EntryRecord] = []
        for e in selected:
            norm_dir = _normalize_dir_name(e.name)
            if e.member_type == "directory" and (
                norm_dir in ("", ".") or norm_dir in all_ancestors
            ):
                continue
            filtered.append(e)
        selected = filtered

    result: dict[str, EntryRecord] = {}
    if view == "logical":
        for e in selected:
            key = _normalize_dir_name(e.name) if e.member_type == "directory" else e.name
            result[key] = e
    else:
        counts: dict[str, int] = {}
        for e in selected:
            base = _normalize_dir_name(e.name) if e.member_type == "directory" else e.name
            occ = counts.get(base, 0)
            counts[base] = occ + 1
            key = f"{base}#{occ}"
            result[key] = e
    return result


def _timestamps_close(left: str | None, right: str | None, tolerance_seconds: float) -> bool:
    if left is None or right is None:
        return left == right
    try:
        dt_l = datetime.fromisoformat(left)
        dt_r = datetime.fromisoformat(right)
        return abs((dt_l - dt_r).total_seconds()) <= tolerance_seconds
    except ValueError:
        return left == right


def _compare_metadata(
    name: str,
    left: EntryRecord,
    right: EntryRecord,
    opts: CompareOptions,
) -> MetadataDiff | None:
    changed: dict[str, tuple[Any, Any]] = {}
    unavailable: list[str] = []

    # Timestamp comparison with precision tolerance.
    l_mod = left.reported.modified_utc
    r_mod = right.reported.modified_utc
    if l_mod is None or r_mod is None:
        if l_mod != r_mod:
            if opts.ignore_missing_metadata:
                unavailable.append("modified_utc")
            else:
                changed["modified_utc"] = (l_mod, r_mod)
    elif not _timestamps_close(l_mod, r_mod, opts.timestamp_tolerance_seconds):
        changed["modified_utc"] = (l_mod, r_mod)

    for field_name in ("mode", "uid", "gid", "uname", "gname"):
        l_val = getattr(left.reported, field_name)
        r_val = getattr(right.reported, field_name)
        if l_val == r_val:
            continue
        if (l_val is None or r_val is None) and opts.ignore_missing_metadata:
            unavailable.append(field_name)
        else:
            changed[field_name] = (l_val, r_val)

    if not changed:
        return None
    return MetadataDiff(
        name=name,
        changed_fields=changed,
        unavailable_fields=tuple(sorted(unavailable)),
    )


def compare_inventories(
    left: Inventory,
    right: Inventory,
    *,
    options: CompareOptions | None = None,
) -> ComparisonReport:
    """Compare two Archivey inventories according to the chosen mode and view."""
    opts = options or CompareOptions()
    limitations: list[str] = []

    if not left.completeness.complete:
        limitations.append(
            f"Left inventory is {left.completeness.status}: equivalence cannot be established."
        )
    if not right.completeness.complete:
        limitations.append(
            f"Right inventory is {right.completeness.status}: equivalence cannot be established."
        )

    if opts.view == "logical":
        if any(not e.is_current_final for e in left.entries):
            limitations.append("Left inventory has entries with non-final is_current state.")
        if any(not e.is_current_final for e in right.entries):
            limitations.append("Right inventory has entries with non-final is_current state.")

    left_map = _select_entries(left, view=opts.view, mode=opts.mode)
    right_map = _select_entries(right, view=opts.view, mode=opts.mode)

    left_keys = set(left_map.keys())
    right_keys = set(right_map.keys())

    raw_removed = sorted(left_keys - right_keys)
    raw_added = sorted(right_keys - left_keys)
    common = sorted(left_keys & right_keys)

    renamed: list[RenameRecord] = []
    removed_set = set(raw_removed)
    added_set = set(raw_added)

    if opts.detect_renames and raw_removed and raw_added:
        # Match removed and added regular files with identical non-empty SHA-256 hashes.
        added_by_hash: dict[str, list[str]] = {}
        for name in raw_added:
            entry = right_map[name]
            if (
                entry.member_type == "file"
                and entry.observed.read_status == "ok"
                and entry.observed.sha256 is not None
                and (entry.observed.bytes_read or 0) > 0
            ):
                added_by_hash.setdefault(entry.observed.sha256, []).append(name)

        for old_name in raw_removed:
            old_entry = left_map[old_name]
            if (
                old_entry.member_type == "file"
                and old_entry.observed.read_status == "ok"
                and old_entry.observed.sha256 is not None
                and (old_entry.observed.bytes_read or 0) > 0
            ):
                candidates = added_by_hash.get(old_entry.observed.sha256)
                if candidates:
                    new_name = candidates.pop(0)
                    removed_set.remove(old_name)
                    added_set.remove(new_name)
                    renamed.append(
                        RenameRecord(
                            old_name=old_name,
                            new_name=new_name,
                            sha256=old_entry.observed.sha256,
                            bytes_read=old_entry.observed.bytes_read or 0,
                        )
                    )

    content_changed: list[ChangeRecord] = []
    type_changed: list[ChangeRecord] = []
    link_target_changed: list[ChangeRecord] = []
    metadata_changed: list[MetadataDiff] = []
    uncertain: list[ChangeRecord] = []
    unchanged_count = 0

    for name in common:
        le = left_map[name]
        re = right_map[name]

        if le.member_type != re.member_type:
            type_changed.append(
                ChangeRecord(
                    name=name,
                    kind="type_changed",
                    reason=f"Member type changed from {le.member_type} to {re.member_type}.",
                    left_type=le.member_type,
                    right_type=re.member_type,
                )
            )
            continue

        if le.member_type in ("symlink", "hardlink"):
            if le.reported.link_target_unrecorded or re.reported.link_target_unrecorded:
                uncertain.append(
                    ChangeRecord(
                        name=name,
                        kind="uncertain",
                        reason="Link target is unrecorded in one or both archives.",
                        left_type=le.member_type,
                        right_type=re.member_type,
                        left_link_target=le.reported.link_target,
                        right_link_target=re.reported.link_target,
                    )
                )
                continue
            if le.reported.link_target != re.reported.link_target:
                link_target_changed.append(
                    ChangeRecord(
                        name=name,
                        kind="link_target_changed",
                        reason="Link target differs.",
                        left_type=le.member_type,
                        right_type=re.member_type,
                        left_link_target=le.reported.link_target,
                        right_link_target=re.reported.link_target,
                    )
                )
                continue

        elif le.member_type == "file":
            l_ok = le.observed.read_status == "ok" and le.observed.sha256 is not None
            r_ok = re.observed.read_status == "ok" and re.observed.sha256 is not None
            if not (l_ok and r_ok):
                uncertain.append(
                    ChangeRecord(
                        name=name,
                        kind="uncertain",
                        reason=(
                            f"Content hash unavailable (left={le.observed.read_status}, "
                            f"right={re.observed.read_status})."
                        ),
                        left_type=le.member_type,
                        right_type=re.member_type,
                        left_sha256=le.observed.sha256,
                        right_sha256=re.observed.sha256,
                    )
                )
                continue
            if le.observed.sha256 != re.observed.sha256:
                content_changed.append(
                    ChangeRecord(
                        name=name,
                        kind="content_changed",
                        reason="Observed SHA-256 differs.",
                        left_type=le.member_type,
                        right_type=re.member_type,
                        left_sha256=le.observed.sha256,
                        right_sha256=re.observed.sha256,
                    )
                )
                continue

        if opts.mode == "full":
            mdiff = _compare_metadata(name, le, re, opts)
            if mdiff is not None:
                metadata_changed.append(mdiff)
                continue

        unchanged_count += 1

    complete = (
        left.completeness.complete
        and right.completeness.complete
        and len(uncertain) == 0
        and len(limitations) == 0
    )
    has_diffs = bool(
        added_set
        or removed_set
        or renamed
        or content_changed
        or type_changed
        or link_target_changed
        or metadata_changed
    )

    if complete and not has_diffs:
        status: CompareStatus = "equivalent"
        equivalent = True
    elif not complete:
        status = "incomplete"
        equivalent = False
    else:
        status = "different"
        equivalent = False

    return ComparisonReport(
        mode=opts.mode,
        view=opts.view,
        status=status,
        complete=complete,
        equivalent=equivalent,
        limitations=tuple(limitations),
        added=tuple(sorted(added_set)),
        removed=tuple(sorted(removed_set)),
        renamed=tuple(renamed),
        content_changed=tuple(content_changed),
        type_changed=tuple(type_changed),
        link_target_changed=tuple(link_target_changed),
        metadata_changed=tuple(metadata_changed),
        uncertain=tuple(uncertain),
        unchanged_count=unchanged_count,
    )
