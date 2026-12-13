"""Human-readable terminal rendering for inventories and comparisons."""

from __future__ import annotations

from archive_inventory.compare import ComparisonReport
from archive_inventory.schema import EntryRecord, Inventory


def _format_bytes(size: int | None) -> str:
    if size is None:
        return "?"
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size_f = size / 1024.0
        if size_f < 1024.0 or unit == "TiB":
            return f"{size_f:.1f} {unit}"
        size = int(size_f)
    return f"{size} B"


def _render_entry_lines(entry: EntryRecord, indent: str = "") -> list[str]:
    lines: list[str] = []
    type_tag = entry.member_type[:4].ljust(4)
    size_str = (
        _format_bytes(entry.observed.bytes_read)
        if entry.observed.bytes_read is not None
        else _format_bytes(entry.reported.size)
    )
    sha_str = (
        entry.observed.sha256[:12]
        if entry.observed.sha256 is not None
        else f"[{entry.observed.read_status}]"
    )
    flags: list[str] = []
    if not entry.is_current:
        flags.append("superseded")
    if not entry.is_current_final:
        flags.append("provisional")
    if entry.reported.is_encrypted:
        flags.append("encrypted")
    if entry.observed.archive_checksum_verified is True:
        flags.append("crc-ok")
    elif entry.observed.archive_checksum_verified is False and entry.member_type == "file":
        flags.append("no-archive-crc")
    if entry.nested_status != "none":
        flags.append(f"nested:{entry.nested_status}")

    flag_str = f" ({', '.join(flags)})" if flags else ""
    target_str = (
        f" -> {entry.reported.link_target}"
        if entry.reported.link_target is not None
        else ""
    )
    lines.append(
        f"{indent}{type_tag}  {size_str:>10}  {sha_str:<14}  {entry.name}{target_str}{flag_str}"
    )
    if entry.observed.error is not None:
        lines.append(
            f"{indent}      ERROR ({entry.observed.error.kind}): {entry.observed.error.message}"
        )
    if entry.nested_inventory is not None:
        nested = entry.nested_inventory
        lines.append(
            f"{indent}  └─ nested [{nested.archive.format_display or 'unknown'}] "
            f"status={nested.completeness.status} entries={nested.summary.total_entries}"
        )
        for child in nested.entries:
            lines.extend(_render_entry_lines(child, indent=indent + "     "))
    return lines


def render_inventory_text(inv: Inventory, *, view: str = "all") -> str:
    """Format an Inventory as readable terminal text."""
    lines: list[str] = []
    fmt = inv.archive.format_display or "unknown"
    lines.append(f"Archive format : {fmt}")
    if inv.archive.listing_cost or inv.archive.access_cost:
        lines.append(
            f"Access profile : listing={inv.archive.listing_cost}, "
            f"access={inv.archive.access_cost}, stream={inv.archive.stream_capability}"
        )
    lines.append(
        f"Status         : {inv.completeness.status} "
        f"(complete={inv.completeness.complete})"
    )
    s = inv.summary
    lines.append(
        f"Summary        : {s.total_entries} entries ({s.current_entries} current, "
        f"{s.duplicate_entries} superseded), {s.regular_files} files "
        f"({s.hashed_files} hashed, {s.unreadable_files} unreadable), "
        f"{s.directories} dirs, {s.symlinks} symlinks, {s.hardlinks} hardlinks"
    )
    if inv.completeness.error is not None:
        err = inv.completeness.error
        lines.append(f"Archive error  : [{err.kind}] {err.message}")
    for lim in inv.completeness.limitations:
        lines.append(f"Limitation     : {lim}")
    if inv.diagnostics:
        lines.append(
            f"Diagnostics    : {len(inv.diagnostics)} recorded"
            + (f" (+{inv.diagnostics_dropped} dropped)" if inv.diagnostics_dropped else "")
        )
    lines.append("")

    entries = inv.entries if view == "all" else tuple(e for e in inv.entries if e.is_current)
    for entry in entries:
        lines.extend(_render_entry_lines(entry))
    return "\n".join(lines)


def render_comparison_text(report: ComparisonReport) -> str:
    """Format a ComparisonReport as readable terminal text."""
    lines: list[str] = [
        f"Comparison status : {report.status} (mode={report.mode}, view={report.view})",
        f"Equivalent        : {report.equivalent} (complete={report.complete})",
        (
            f"Summary           : {report.unchanged_count} unchanged, "
            f"{len(report.added)} added, {len(report.removed)} removed, "
            f"{len(report.renamed)} renamed, {len(report.content_changed)} content changed, "
            f"{len(report.type_changed)} type changed, "
            f"{len(report.link_target_changed)} link target changed, "
            f"{len(report.metadata_changed)} metadata changed, "
            f"{len(report.uncertain)} uncertain"
        ),
    ]
    for lim in report.limitations:
        lines.append(f"Limitation        : {lim}")

    if report.added:
        lines.append("\nAdded:")
        for name in report.added:
            lines.append(f"  + {name}")
    if report.removed:
        lines.append("\nRemoved:")
        for name in report.removed:
            lines.append(f"  - {name}")
    if report.renamed:
        lines.append("\nRenamed:")
        for r in report.renamed:
            lines.append(f"  R {r.old_name} -> {r.new_name} (sha256={r.sha256[:12]})")
    if report.content_changed:
        lines.append("\nContent changed:")
        for c in report.content_changed:
            lines.append(
                f"  M {c.name} ({(c.left_sha256 or '?')[:12]} -> {(c.right_sha256 or '?')[:12]})"
            )
    if report.type_changed:
        lines.append("\nType changed:")
        for c in report.type_changed:
            lines.append(f"  T {c.name} ({c.left_type} -> {c.right_type})")
    if report.link_target_changed:
        lines.append("\nLink target changed:")
        for c in report.link_target_changed:
            lines.append(f"  L {c.name} ({c.left_link_target} -> {c.right_link_target})")
    if report.metadata_changed:
        lines.append("\nMetadata changed:")
        for m in report.metadata_changed:
            fields = ", ".join(sorted(m.changed_fields.keys()))
            lines.append(f"  ~ {m.name} ({fields})")
    if report.uncertain:
        lines.append("\nUncertain:")
        for u in report.uncertain:
            lines.append(f"  ? {u.name}: {u.reason}")
    return "\n".join(lines)
