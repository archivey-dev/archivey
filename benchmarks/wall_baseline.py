"""Wall-artifact provenance helpers (stdlib only).

Used by ``benchmarks/harness.py``.

Provenance fields on harness JSON:

- ``measured_at`` — UTC ISO-8601 when ratios were actually timed (Z suffix)
- ``source_run_id`` / ``source_sha`` — Actions identity of that measurement
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any


def utc_now_iso() -> str:
    """UTC timestamp with ``Z`` suffix, second precision."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def measurement_provenance(
    *,
    run_id: str | None = None,
    sha: str | None = None,
) -> dict[str, str]:
    """Fresh measurement stamps for a full harness run."""
    out: dict[str, str] = {"measured_at": utc_now_iso()}
    rid = run_id if run_id is not None else os.environ.get("GITHUB_RUN_ID")
    commit = sha if sha is not None else os.environ.get("GITHUB_SHA")
    if rid:
        out["source_run_id"] = rid
    if commit:
        out["source_sha"] = commit
    return out


def wall_ratio_map(payload: dict[str, Any]) -> dict[str, float]:
    """Case name → wall_ratio from a harness JSON payload."""
    out: dict[str, float] = {}
    for row in payload.get("results", []):
        if not isinstance(row, dict):
            continue
        name = row.get("case")
        ratio = row.get("wall_ratio")
        # bool is a subclass of int — reject it explicitly.
        if (
            isinstance(name, str)
            and isinstance(ratio, (int, float))
            and not isinstance(ratio, bool)
        ):
            out[name] = float(ratio)
    return out


def overlapping_wall_ratio_count(
    results: list[Any],
    previous: dict[str, Any],
) -> int:
    """How many current cases have a positive prior ``wall_ratio`` to compare."""
    prior = wall_ratio_map(previous)
    count = 0
    for r in results:
        ratio = getattr(r, "wall_ratio", None)
        if ratio is None:
            continue
        name = getattr(r, "case", None)
        if not isinstance(name, str):
            continue
        old = prior.get(name)
        if old is not None and old > 0:
            count += 1
    return count
