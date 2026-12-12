import argparse
import json
import logging
import os
import sys
import tempfile
from importlib.resources import files
from pathlib import Path
from typing import Protocol, cast

from .compare import Comparison, compare
from .model import Inventory, Issue
from .scan import ScanOptions, scan


def load(name: str, kind: str, hint: str | None) -> Inventory:
    is_inventory = kind == "inventory" or (
        kind == "auto" and hint is None and name.lower().endswith(".json")
    )
    if not is_inventory:
        return scan(
            sys.stdin.buffer if name == "-" else Path(name),
            ScanOptions(format_hint=hint),
        )

    from jsonschema import Draft202012Validator

    if name == "-":
        data = json.load(sys.stdin)
    else:
        data = json.loads(Path(name).read_text(encoding="utf-8"))
    schema = json.loads(
        files("archive_inventory").joinpath("inventory.schema.json").read_text()
    )
    error = next(Draft202012Validator(schema).iter_errors(data), None)
    if error is not None:
        raise ValueError(
            f"Invalid version 1 inventory at {error.json_path}: {error.validator}"
        )
    return cast(Inventory, data)


def describe_issue(issue: Issue) -> str:
    missing = issue.get("missing", [])
    details = f" (requires {' or '.join(missing)})" if missing else ""
    return f"{issue['stage']} {issue['code']}{details}"


def inventory_text(data: Inventory, current: bool, indent: str = "") -> str:
    fmt = data["format"]
    lines = [
        indent
        + (
            f"{fmt['container']}/{fmt['stream']}  {data['status']}"
            if fmt
            else data["status"]
        )
    ]
    for m in data["members"]:
        if current and m["current"] is False:
            continue
        suffix = ""
        if m["listing_state"] != "listed":
            suffix = f" [{m['listing_state']}]"
        elif m["current"] is False:
            suffix = " [superseded]"
        target = m["metadata"]["link_target"]
        link = f" -> {target!a}" if target is not None else ""
        content = m["content"]["sha256"] or m["content"]["status"]
        lines.append(
            f"{indent}#{m['occurrence']} {m['type']:10} {m['name']!a}{link}{suffix}  {content}"
        )
        lines.extend(indent + "  " + describe_issue(error) for error in m["issues"])
        child = m["nested"]
        if child is not None and child["status"] != "ordinary":
            if child["inventory"] is not None:
                lines.append(
                    inventory_text(child["inventory"], current, indent + "  ").rstrip(
                        "\n"
                    )
                )
            else:
                lines.append(f"{indent}  nested {child['status']}")
    lines.extend(indent + describe_issue(issue) for issue in data["issues"])
    lines.extend(
        f"{indent}diagnostic {name} ×{count}"
        for name, count in sorted(data["diagnostics"].items())
    )
    return "\n".join(lines) + "\n"


def comparison_text(data: Comparison) -> str:
    lines = [
        f"{data['status']}  (left {data['left_status']}, right {data['right_status']})"
    ]
    for e in data["entries"]:
        details = [*e["metadata"], *(f"uncertain {field}" for field in e["uncertain"])]
        suffix = f" ({', '.join(details)})" if details else ""
        lines.append(f"{', '.join(e['changes']):16} {e['name']!a}{suffix}")
    for move in data["possible_renames"]:
        lines.append(f"possible rename  {move['old']!a} -> {move['new']!a}")
    return "\n".join(lines) + "\n"


class TextOutput(Protocol):
    def write(self, text: str, /) -> object: ...


def emit(
    stream: TextOutput,
    data: Inventory | Comparison,
    rendered: str | None,
) -> None:
    if rendered is None:
        json.dump(data, stream, ensure_ascii=True, indent=2, sort_keys=True)
        stream.write("\n")
    else:
        stream.write(rendered)


def publish(
    data: Inventory | Comparison, rendered: str | None, output: Path | None
) -> None:
    if output is None:
        emit(sys.stdout, data, rendered)
        sys.stdout.flush()
        return
    # Publish only after writing the complete JSON, including on interruption.
    staging = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output.parent,
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as stream:
            staging = Path(stream.name)
            emit(stream, data, rendered)
        os.replace(staging, output)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def bounded_integer(value: str, minimum: int, maximum: int) -> int:
    count = int(value)
    if not minimum <= count <= maximum:
        raise argparse.ArgumentTypeError(
            f"Expected an integer between {minimum} and {maximum}"
        )
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="archive-inventory")
    commands = parser.add_subparsers(dest="command", required=True)
    scanning = commands.add_parser("scan", help="inventory an archive")
    scanning.add_argument("source", help="archive path or - for standard input")
    scanning.add_argument(
        "--current",
        action="store_true",
        help="hide superseded members in terminal output",
    )
    scanning.add_argument(
        "--format", help="supply Archivey's format name instead of detecting"
    )
    scanning.add_argument(
        "--recursive",
        action="store_true",
        help="look inside members using seekable staging",
    )
    scanning.add_argument(
        "--max-depth", type=lambda n: bounded_integer(n, 0, 32), default=2
    )
    scanning.add_argument(
        "--max-nested-mib", type=lambda n: bounded_integer(n, 1, 1 << 20), default=64
    )
    comparing = commands.add_parser(
        "compare", help="compare archives or saved inventories"
    )
    comparing.add_argument("left")
    comparing.add_argument("right")
    comparing.add_argument(
        "--content-only", action="store_true", help="ignore permissions and timestamps"
    )
    for side in ("left", "right"):
        comparing.add_argument(
            f"--{side}-kind", choices=("auto", "archive", "inventory"), default="auto"
        )
        comparing.add_argument(
            f"--{side}-format", help="supply Archivey's source format name"
        )
    for command in (scanning, comparing):
        command.add_argument("--json", action="store_true", help="write versioned JSON")
        command.add_argument("--output", type=Path, help="write JSON to this file")
    args = parser.parse_args(argv)
    if args.command == "scan" and args.current and (args.json or args.output):
        parser.error(
            "--current is a terminal view. JSON always includes all occurrences"
        )
    if args.command == "compare" and args.left == args.right == "-":
        parser.error("standard input can only be used once")
    archive_log = logging.getLogger("archivey")
    handler = logging.NullHandler()
    archive_log.addHandler(handler)
    try:
        sources = [args.source] if args.command == "scan" else [args.left, args.right]
        if args.output and any(
            name != "-" and Path(name).resolve() == args.output.resolve()
            for name in sources
        ):
            raise ValueError("Output must be different from every input")
        json_output = args.json or args.output
        if args.command == "scan":
            options = ScanOptions(
                max_depth=args.max_depth if args.recursive else None,
                nested_bytes=args.max_nested_mib << 20,
                format_hint=args.format,
            )
            inventory = scan(
                sys.stdin.buffer if args.source == "-" else Path(args.source), options
            )
            rendered = None if json_output else inventory_text(inventory, args.current)
            publish(inventory, rendered, args.output)
            return {"complete": 0, "incomplete": 2, "failed": 3, "interrupted": 130}[
                inventory["status"]
            ]

        left = load(args.left, args.left_kind, args.left_format)
        right = load(args.right, args.right_kind, args.right_format)
        result = compare(left, right, content_only=args.content_only)
        publish(result, None if json_output else comparison_text(result), args.output)
        statuses = left["status"], right["status"]
        if "interrupted" in statuses:
            return 130
        if "failed" in statuses:
            return 3
        return {"identical": 0, "different": 1, "incomplete": 2}[result["status"]]
    except (ValueError, OSError) as error:
        print(f"archive-inventory: {error}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 130
    finally:
        archive_log.removeHandler(handler)
