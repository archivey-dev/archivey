"""The rapidgzip worker script, as a file: what it may import, and how it starts.

Every rapidgzip child runs ``rapidgzip_worker.py`` as a script (``python -P``), and the
parent imports the same file for its constants. It may not import ``archivey`` or
rapidgzip at module level.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

from archivey.internal.streams.codecs import rapidgzip_worker

_WORKER = str(rapidgzip_worker.__file__)


def _run(probe: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-P", "-c", probe],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _modules_added_by(code: str) -> set[str]:
    probe = textwrap.dedent(
        f"""
        import sys
        before = set(sys.modules)
        {code}
        new = sorted(set(sys.modules) - before)
        print(",".join(new))
        """
    )
    return {m for m in _run(probe).split(",") if m}


def test_loading_the_worker_imports_no_archivey() -> None:
    """At module level the worker imports a few small standard-library modules. An
    ``archivey`` import there loads the whole library into every child, which ran
    unnoticed because the child's interpreter can import it. What those modules pull in
    differs by build (free-threaded Python preloads less), so the allowance is what
    importing them directly adds in the same interpreter."""
    new = _modules_added_by(
        "import importlib.util; "
        f"spec = importlib.util.spec_from_file_location('w', {_WORKER!r}); "
        "spec.loader.exec_module(importlib.util.module_from_spec(spec))"
    )
    allowed = _modules_added_by(
        "import importlib.util, __future__, marshal, signal, struct, enum, "
        "functools, io, os, queue, threading, time"
    )
    assert new <= allowed, sorted(new - allowed)
    assert not {m for m in new if m.split(".")[0] in {"archivey", "rapidgzip"}}


def test_turning_off_core_dumps_survives_a_python_without_ctypes() -> None:
    """A Python built without ``_ctypes`` (no libffi at build time, some minimal images)
    still runs the worker: turning dumps off is best effort, so a missing ``ctypes``
    skips the ``prctl`` step instead of ending the child before it decodes."""
    probe = textwrap.dedent(
        f"""
        import importlib.util, sys
        sys.modules["ctypes"] = None  # import ctypes now raises ImportError
        spec = importlib.util.spec_from_file_location("w", {_WORKER!r})
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.prepare_child()
        print("returned")
        """
    )
    assert _run(probe) == "returned"
