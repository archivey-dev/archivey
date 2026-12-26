#!/usr/bin/env python3
"""Rewrite the pins of ``tests/test_zipdiff_corpus.py``.

From an archivey checkout on Linux, with ZipDiff's ZIPs built as that test says::

    uv run python scripts/fixtures/gen_zipdiff_expected.py ZipDiff/constructions

It extracts every ZIP the five ways the test does and writes
``tests/fixtures/zipdiff/expected.json``. ZIPs of one type with the same result in every
run share an entry, so a change shows as a short diff.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from tests.test_zipdiff_corpus import EXPECTED_PATH, collapse, run_case  # noqa: E402


def _run(archive: Path) -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix="zipdiff-") as tmp:
        return run_case(archive, Path(tmp))


def _shared(runs: dict[str, str]) -> dict[str, str]:
    """``runs`` with the runs that gave the same line under one key."""
    by_line: dict[str, list[str]] = defaultdict(list)
    for run, line in runs.items():
        by_line[line].append(run)
    return {" ".join(names): line for line, names in by_line.items()}


def _render(commit: str, types: dict[str, dict[str, list[int]]]) -> str:
    """The pins as JSON, one line per group of ZIPs."""
    blocks = []
    for kind, groups in types.items():
        lines = [
            json.dumps({"zips": collapse(numbers), "runs": json.loads(runs)})
            for runs, numbers in sorted(groups.items(), key=lambda item: min(item[1]))
        ]
        blocks.append(f' "{kind}": [\n  ' + ",\n  ".join(lines) + "\n ]")
    body = ",\n".join(blocks)
    return f'{{"zipdiff": "{commit}", "types": {{\n{body}\n}}}}\n'


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("constructions", type=Path)
    root: Path = parser.parse_args().constructions
    commit = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    archives = sorted(root.glob("*/*.zip"))
    if not archives:
        parser.error(f"no ZIPs under {root}: build them as the test's docstring says")
    types: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    with ProcessPoolExecutor() as pool:
        for path, runs in zip(archives, pool.map(_run, archives, chunksize=50)):
            kind, number = path.stem.split("-")
            types[kind][json.dumps(_shared(runs))].append(int(number))
    EXPECTED_PATH.parent.mkdir(parents=True, exist_ok=True)
    EXPECTED_PATH.write_text(_render(commit, types), encoding="utf-8")


if __name__ == "__main__":
    main()
