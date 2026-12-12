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


def logical(inventory: Inventory) -> dict[str, list[Member]]:
    result: dict[str, list[Member]] = defaultdict(list)
    for member in inventory["members"]:
        if member["current"] is not False:
            name = (
                member["name"].removesuffix("/")
                if member["type"] == "directory"
                else member["name"]
            )
            result[name].append(member)
    return result


def parents(entries: dict[str, list[Member]]) -> set[str]:
    result: set[str] = set()
    for name in entries:
        parent, delimiter, _ = name.rpartition("/")
        while delimiter and parent not in result:
            result.add(parent)
            parent, delimiter, _ = parent.rpartition("/")
    return result


def directory(members: list[Member]) -> bool:
    return len(members) == 1 and members[0]["type"] == "directory"


def timestamp(left: str | None, right: str | None) -> str:
    if left is None or right is None:
        return "equal" if left is right else "unknown"
    a, b = datetime.fromisoformat(left), datetime.fromisoformat(right)
    if (a.utcoffset() is None) != (b.utcoffset() is None):
        return "unknown"
    return "equal" if a == b else "different"


def classify(old: Member, new: Member, content_only: bool, entry: Change) -> None:
    changes, metadata, uncertain = (
        entry["changes"],
        entry["metadata"],
        entry["uncertain"],
    )
    if old["current"] is None or new["current"] is None:
        uncertain.append("membership")
        return
    if old["type"] != new["type"]:
        changes.append("type")
    elif old["type"] == "file":
        x, y = old["content"]["sha256"], new["content"]["sha256"]
        if x is None or y is None:
            uncertain.append("content")
        elif x != y:
            changes.append("content")
        for member in (old, new):
            if (
                member["content"]["verifiable"] == "checksum"
                and member["content"]["verified"] != "checksum"
            ):
                uncertain.append("archive_checksum")
                break
    elif old["type"] in {"symlink", "hardlink"}:
        x, y = old["metadata"]["link_target"], new["metadata"]["link_target"]
        if x is None or y is None:
            uncertain.append("link_target")
        elif x != y:
            changes.append("link_target")
    elif old["type"] != "directory":
        uncertain.append("type_details")
    if not content_only:
        xmode, ymode = old["metadata"]["mode"], new["metadata"]["mode"]
        if xmode != ymode:
            (uncertain if xmode is None or ymode is None else metadata).append("mode")
        time = timestamp(old["metadata"]["modified"], new["metadata"]["modified"])
        if time != "equal":
            (metadata if time == "different" else uncertain).append("modified")
        if metadata:
            changes.append("metadata")


def compare(
    left: Inventory, right: Inventory, *, content_only: bool = False
) -> Comparison:
    a, b = logical(left), logical(right)
    a_parents, b_parents = (parents(a), parents(b)) if content_only else (set(), set())
    entries: list[Change] = []
    added: dict[str, list[str]] = defaultdict(list)
    removed: dict[str, list[str]] = defaultdict(list)
    for name in sorted(a.keys() | b.keys()):
        old, new = a.get(name, []), b.get(name, [])
        entry: Change = {"name": name, "changes": [], "metadata": [], "uncertain": []}
        if len(old) > 1 or len(new) > 1:
            entry["uncertain"].append("path_collision")
        elif old and new:
            classify(old[0], new[0], content_only, entry)
        else:
            missing, present = (right, old) if old else (left, new)
            other_parents = b_parents if old else a_parents
            if missing["listing"] != "complete" or present[0]["current"] is None:
                entry["uncertain"].append("membership")
            elif directory(present) and name in other_parents:
                entry["changes"].append("unchanged")
            else:
                entry["changes"].append("removed" if old else "added")
                digest = present[0]["content"]["sha256"]
                if digest is not None:
                    (removed if old else added)[digest].append(name)
        if not entry["changes"]:
            entry["changes"].append("uncertain" if entry["uncertain"] else "unchanged")
        entries.append(entry)
    moves: list[Move] = [
        {"old": removed[digest][0], "new": added[digest][0]}
        for digest in sorted(removed.keys() & added.keys())
        if len(removed[digest]) == len(added[digest]) == 1
    ]
    incomplete = any(
        i["status"] != "complete" or i["listing"] != "complete" for i in (left, right)
    ) or any(e["uncertain"] for e in entries)
    different = any(e["changes"] not in (["unchanged"], ["uncertain"]) for e in entries)
    return {
        "kind": "archive-comparison",
        "schema_version": 1,
        "status": "incomplete"
        if incomplete
        else "different"
        if different
        else "identical",
        "content_only": content_only,
        "left_status": left["status"],
        "right_status": right["status"],
        "entries": entries,
        "possible_renames": moves,
    }
