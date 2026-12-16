"""TEMPORARY: dump link-parity outcomes on Windows CI. Removed before merge."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from archivey import ExtractionPolicy
from archivey.types import OverwritePolicy
from tests.test_link_parity_property import _extract, _tar

S = [("file", "src1", b"1"), ("file", "src2", b"2")]
CASES = [
    (
        S
        + [
            ("file", "b", b"f0"),
            ("file", "B", b"f1"),
            ("dir", "a", None),
            ("hard", "B", "B"),
            ("file", "a", b"f4"),
            ("file", "a", b"f5"),
        ],
        "REPLACE",
        "STRICT",
    ),
    (
        S + [("file", "b", b"f0"), ("file", "B", b"f1"), ("hard", "B", "B")],
        "REPLACE",
        "STRICT",
    ),
    (S + [("file", "b", b"f0"), ("file", "B", b"f1")], "REPLACE", "STRICT"),
    (S + [("file", "b", b"f0"), ("file", "B", b"f1")], "REPLACE", "TRUSTED"),
    (
        S
        + [
            ("file", "a", b"f0"),
            ("hard", "a", "a"),
            ("hard", "A", "a"),
            ("file", "b", b"f3"),
        ],
        "REPLACE",
        "TRUSTED",
    ),
    (
        S + [("hard", "a", "src2"), ("hard", "A", "src2"), ("file", "b", b"f3")],
        "REPLACE",
        "TRUSTED",
    ),
    (S + [("file", "a", b"f0"), ("hard", "A", "a")], "REPLACE", "TRUSTED"),
    (S + [("file", "a", b"f0"), ("hard", "A", "a")], "REPLACE", "STRICT"),
]


@pytest.mark.skipif(os.name != "nt", reason="diagnostic for Windows CI")
def test_dump() -> None:
    lines = []
    for specs, ow, pol in CASES:
        data = _tar(specs)
        kw = {"overwrite": OverwritePolicy[ow], "policy": ExtractionPolicy[pol]}
        base = Path(tempfile.mkdtemp())
        lines.append(f"=== {pol} {ow} {[s[:2] for s in specs[2:]]}")
        for mode in ("ref", "held", "stream"):
            run = _extract(
                data, base / mode, held=mode == "held", streaming=mode == "stream", **kw
            )
            lines.append(f"  {mode}: {[r[:3] for r in run[0]]}")
            lines.append(f"  {mode} tree: {sorted(run[1].items())}")
            lines.append(f"  {mode} listdir: {sorted(os.listdir(base / mode))}")
        shutil.rmtree(base, ignore_errors=True)
    pytest.fail("\n".join(lines))
