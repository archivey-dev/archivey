"""Command-line interface for archive-inventory.

Exit codes:
    0 - Success (and for compare: inventories are equivalent)
    1 - Differences found (complete comparison)
    2 - Partial or incomplete result (cannot guarantee completeness/equivalence)
    3 - Fatal error (cannot open archive, invalid JSON, bad arguments)
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from archive_inventory.compare import CompareOptions, compare_inventories
from archive_inventory.render import render_comparison_text, render_inventory_text
from archive_inventory.scanner import ScanOptions, scan_archive
from archive_inventory.schema import Inventory

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_INCOMPLETE = 2
EXIT_ERROR = 3


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="archive-inventory",
        description="Generate deterministic archive inventories and compare archives without extracting.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    scan_p = sub.add_parser("scan", help="Scan an archive (or '-' for stdin) into an inventory.")
    scan_p.add_argument("source", help="Path to an archive file, directory, or '-' for stdin.")
    scan_p.add_argument("--json", action="store_true", help="Emit JSON output to stdout.")
    scan_p.add_argument("--output", "-o", type=Path, help="Write JSON inventory to a file.")
    scan_p.add_argument(
        "--view",
        choices=("all", "logical"),
        default="all",
        help="Terminal display view ('all' occurrences or 'logical' current entries). JSON always includes all occurrences.",
    )
    scan_p.add_argument("--no-hash", action="store_true", help="Skip reading/hashing regular file contents.")
    scan_p.add_argument("--streaming", action="store_true", help="Force Archivey streaming=True mode.")
    scan_p.add_argument("--pipe", action="store_true", help="Force Archivey pipe=True mode.")
    scan_p.add_argument(
        "--stage",
        action="store_true",
        help="Explicitly stage non-seekable input (e.g. stdin) to a temporary file so seekable formats and recursion work.",
    )
    scan_p.add_argument("--recursive", "-r", action="store_true", help="Recursively scan nested archives.")
    scan_p.add_argument("--max-depth", type=int, default=3, help="Maximum nesting depth for --recursive (default: 3).")
    scan_p.add_argument("--password", help="Password for encrypted archives.")
    scan_p.add_argument("--format", help="Override archive format detection (e.g. zip, tar.gz).")
    scan_p.add_argument("--quiet", "-q", action="store_true", help="Suppress progress messages on stderr.")

    cmp_p = sub.add_parser(
        "compare",
        help="Compare two archives, two JSON inventories, or an inventory against a live archive.",
    )
    cmp_p.add_argument("left", help="Left archive path or JSON inventory file.")
    cmp_p.add_argument("right", help="Right archive path or JSON inventory file.")
    cmp_p.add_argument("--json", action="store_true", help="Emit JSON comparison report to stdout.")
    cmp_p.add_argument("--output", "-o", type=Path, help="Write JSON comparison report to a file.")
    cmp_p.add_argument(
        "--mode",
        choices=("content", "full"),
        default="content",
        help="Comparison mode: 'content' ignores format/metadata differences; 'full' compares metadata too.",
    )
    cmp_p.add_argument(
        "--view",
        choices=("logical", "all"),
        default="logical",
        help="Compare 'logical' current entries or 'all' duplicate occurrences.",
    )
    cmp_p.add_argument("--no-renames", action="store_true", help="Disable hash-based rename detection.")
    cmp_p.add_argument(
        "--timestamp-tolerance",
        type=float,
        default=2.0,
        help="Seconds of timestamp tolerance in --mode full (default: 2.0 for ZIP DOS precision).",
    )
    cmp_p.add_argument("--password", help="Password if comparing encrypted live archives.")
    cmp_p.add_argument("--quiet", "-q", action="store_true", help="Suppress progress messages on stderr.")

    return parser


def _load_or_scan(target: str, *, password: str | None, quiet: bool) -> Inventory:
    path = Path(target)
    if path.suffix.lower() == ".json" and path.is_file():
        return Inventory.from_json(path.read_text(encoding="utf-8"))
    if not quiet:
        print(f"Scanning {target}...", file=sys.stderr)
    return scan_archive(path, options=ScanOptions(password=password))


def _cmd_scan(args: argparse.Namespace) -> int:
    opts = ScanOptions(
        hash_files=not args.no_hash,
        streaming=args.streaming,
        pipe=args.pipe,
        stage_non_seekable=args.stage,
        recursive=args.recursive,
        max_depth=args.max_depth,
        password=args.password,
        format=args.format,
    )
    source = sys.stdin.buffer if args.source == "-" else Path(args.source)
    inv = scan_archive(source, options=opts)

    if args.output is not None:
        args.output.write_text(inv.to_json() + "\n", encoding="utf-8")
        if not args.quiet:
            print(f"Wrote inventory to {args.output}", file=sys.stderr)
        if not args.json:
            print(render_inventory_text(inv, view=args.view))
    elif args.json:
        print(inv.to_json())
    else:
        print(render_inventory_text(inv, view=args.view))

    if inv.completeness.status == "complete":
        return EXIT_OK
    if inv.completeness.status == "partial":
        return EXIT_INCOMPLETE
    return EXIT_ERROR


def _cmd_compare(args: argparse.Namespace) -> int:
    try:
        left_inv = _load_or_scan(args.left, password=args.password, quiet=args.quiet)
        right_inv = _load_or_scan(args.right, password=args.password, quiet=args.quiet)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error loading input: {exc}", file=sys.stderr)
        return EXIT_ERROR

    opts = CompareOptions(
        mode=args.mode,
        view=args.view,
        detect_renames=not args.no_renames,
        timestamp_tolerance_seconds=args.timestamp_tolerance,
    )
    report = compare_inventories(left_inv, right_inv, options=opts)

    if args.output is not None:
        args.output.write_text(report.to_json() + "\n", encoding="utf-8")
        if not args.quiet:
            print(f"Wrote comparison report to {args.output}", file=sys.stderr)
    if args.json:
        print(report.to_json())
    elif args.output is None:
        print(render_comparison_text(report))

    if report.status == "equivalent":
        return EXIT_OK
    if report.status == "different":
        return EXIT_DIFF
    return EXIT_INCOMPLETE


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "scan":
        return _cmd_scan(args)
    if args.command == "compare":
        return _cmd_compare(args)
    return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
