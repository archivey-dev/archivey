from collections import defaultdict
from datetime import datetime
from typing import TypedDict

from .model import Inventory, Member


class Change(TypedDict):
    name: str
    changes: list[str]
    metadata: list[str]
    uncertain: list[str]


class Move(TypedDict):
    old: str
    new: str


class Comparison(TypedDict):
    kind: str
    schema_version: int
    status: str
    content_only: bool
    left_status: str
    right_status: str
    entries: list[Change]
    possible_renames: list[Move]


def logical(inventory: Inventory) -> dict[str, Member]:
    return {
        m["name"]: m for m in inventory["members"]
        if m["current"] is True
    }


def timestamp(left: str | None, right: str | None) -> str:
    if left is None or right is None:
        return "equal" if left is right else "unknown"
    a, b = datetime.fromisoformat(left), datetime.fromisoformat(right)
    if (a.tzinfo is None) != (b.tzinfo is None):
        return "unknown"
    return "equal" if a == b else "different"


def compare(left: Inventory, right: Inventory, *, content_only: bool = False) -> Comparison:
    a, b = logical(left), logical(right)
    entries: list[Change] = []
    added: dict[str, list[str]] = defaultdict(list)
    removed: dict[str, list[str]] = defaultdict(list)
    for name in sorted(a.keys() | b.keys()):
        old, new = a.get(name), b.get(name)
        changes: list[str] = []
        metadata: list[str] = []
        uncertain: list[str] = []
        if old is None or new is None:
            missing = left if old is None else right
            if missing["listing"] == "complete":
                changes.append("added" if old is None else "removed")
                member = new if old is None else old
                assert member is not None
                digest = member["content"]["sha256"]
                if digest is not None:
                    (added if old is None else removed)[digest].append(name)
            else:
                uncertain.append("membership")
        elif old["type"] != new["type"]:
            changes.append("type")
        elif old["type"] == "file":
            x, y = old["content"]["sha256"], new["content"]["sha256"]
            if x is None or y is None:
                uncertain.append("content")
            elif x != y:
                changes.append("content")
        elif old["type"] in {"symlink", "hardlink"}:
            x, y = old["metadata"]["link_target"], new["metadata"]["link_target"]
            if x is None or y is None:
                uncertain.append("link_target")
            elif x != y:
                changes.append("link_target")
        elif old["type"] != "directory":
            uncertain.append("type_details")
        if old is not None and new is not None and not content_only:
            xmode, ymode = old["metadata"]["mode"], new["metadata"]["mode"]
            if xmode != ymode:
                (uncertain if xmode is None or ymode is None else metadata).append("mode")
            time = timestamp(old["metadata"]["modified"], new["metadata"]["modified"])
            if time != "equal":
                (metadata if time == "different" else uncertain).append("modified")
            if metadata:
                changes.append("metadata")
        entries.append({"name": name, "changes": changes or ["uncertain" if uncertain else "unchanged"],
                        "metadata": metadata, "uncertain": uncertain})
    moves: list[Move] = [
        {"old": removed[digest][0], "new": added[digest][0]}
        for digest in sorted(removed.keys() & added.keys())
        if len(removed[digest]) == len(added[digest]) == 1
    ]
    incomplete = left["status"] != "complete" or right["status"] != "complete" or any(
        e["uncertain"] for e in entries
    )
    different = any(e["changes"] not in (["unchanged"], ["uncertain"]) for e in entries)
    return {"kind": "archive-comparison", "schema_version": 1,
            "status": "incomplete" if incomplete else "different" if different else "identical",
            "content_only": content_only, "left_status": left["status"], "right_status": right["status"],
            "entries": entries, "possible_renames": moves}
