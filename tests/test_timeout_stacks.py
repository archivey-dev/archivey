"""A test that hangs under pytest-xdist names where it hung.

pytest-timeout's thread method prints every thread's stack and ends the worker, but
under xdist that print never reaches the run's output: the run says only that the
worker crashed. ``tests/timeout_stacks.py`` writes the stacks to the real stderr just
before that, which xdist passes through.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("xdist")

_TESTS = Path(__file__).resolve().parent


def test_a_hung_test_under_xdist_prints_where_it_hung(tmp_path: Path) -> None:
    (tmp_path / "test_hang.py").write_text(
        textwrap.dedent(
            """
            import threading

            def _waits_for_nothing_in_particular():
                threading.Event().wait(30)

            def test_hangs():
                _waits_for_nothing_in_particular()
            """
        )
    )
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(_TESTS), str(tmp_path)])}
    env.pop("PYTEST_ADDOPTS", None)
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "test_hang.py",
            "-p",
            "timeout_stacks",
            "-n",
            "1",
            "--timeout=3",
            "-o",
            "timeout_method=thread",
            "-p",
            "no:cacheprovider",
            "-q",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=50,
        check=False,
    )
    output = run.stdout.decode(errors="replace") + run.stderr.decode(errors="replace")
    assert "crashed" in output, output
    assert "_waits_for_nothing_in_particular" in output, output
