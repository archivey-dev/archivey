import argparse
import json
import logging
import sys
from pathlib import Path
from typing import cast

from .compare import Comparison, compare
from .model import Inventory
from .scan import scan


def load(name: str) -> Inventory:
    if name == "-":
        return scan(sys.stdin.buffer)
    path = Path(name)
    if path.suffix.lower() != ".json":
        return scan(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("kind") != "archive-inventory" or data.get("schema_version") != 1:
        raise ValueError("Expected a version 1 archive inventory")
    return cast(Inventory, data)


def inventory_text(data: Inventory, current: bool) -> str:
    fmt = data["format"]
    lines = [f'{fmt["container"]}/{fmt["stream"]}  {data["status"]}' if fmt else data["status"]]
    for m in data["members"]:
        if not current or m["current"] is not False:
            lines.append(f'{m["type"]:10} {m["content"]["sha256"] or m["content"]["status"]:64} {ascii(m["name"])}')
    for error in data["issues"]:
        lines.append(f'{error["stage"]}  {error["code"]}')
    return "\n".join(lines) + "\n"


def comparison_text(data: Comparison) -> str:
    lines = [data["status"]]
    for e in data["entries"]:
        lines.append(f'{", ".join(e["changes"]):16} {ascii(e["name"])}')
    for move in data["possible_renames"]:
        lines.append(f'possible rename  {ascii(move["old"])} -> {ascii(move["new"])}')
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="archive-inventory")
    subs = parser.add_subparsers(dest="command", required=True)
    scanning = subs.add_parser("scan")
    scanning.add_argument("source")
    scanning.add_argument("--current", action="store_true")
    comparing = subs.add_parser("compare")
    comparing.add_argument("left")
    comparing.add_argument("right")
    comparing.add_argument("--content-only", action="store_true")
    for command in (scanning, comparing):
        command.add_argument("--json", action="store_true")
        command.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    logging.getLogger("archivey").addHandler(logging.NullHandler())
    try:
        if args.command == "scan":
            inventory = scan(sys.stdin.buffer if args.source == "-" else Path(args.source))
            rendered = (json.dumps(inventory, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
                        if args.json or args.output else inventory_text(inventory, args.current))
            code = {"complete": 0, "incomplete": 2, "failed": 3, "interrupted": 130}[inventory["status"]]
        else:
            if args.left == args.right == "-":
                parser.error("standard input can only be used once")
            left, right = load(args.left), load(args.right)
            result = compare(left, right, content_only=args.content_only)
            rendered = (json.dumps(result, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
                        if args.json or args.output else comparison_text(result))
            code = (130 if "interrupted" in (left["status"], right["status"]) else
                    3 if "failed" in (left["status"], right["status"]) else
                    {"identical": 0, "different": 1, "incomplete": 2}[result["status"]])
        if args.output:
            args.output.write_text(rendered, encoding="utf-8")
        else:
            sys.stdout.write(rendered)
        return code
    except (ValueError, OSError) as error:
        print(f"archive-inventory: {error}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 130
