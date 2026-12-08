"""A child process archivey owns is never left running, nor its stderr open, when an
interrupt (Ctrl-C) lands while teardown waits for the child to exit."""

from __future__ import annotations

import io
import subprocess
import sys
from typing import Any

import pytest

from archivey.internal.streams import child_process


def _sleeping_child() -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )


def test_an_interrupted_wait_kills_the_child() -> None:
    proc = _sleeping_child()
    real_wait = proc.wait

    def interrupted_once(timeout: float | None = None) -> int:
        if timeout is not None:
            raise KeyboardInterrupt
        return real_wait()

    proc.wait = interrupted_once  # type: ignore[method-assign]
    try:
        with pytest.raises(KeyboardInterrupt):
            child_process.wait_or_kill(proc)
        # Raises TimeoutExpired if the interrupted wait left the child running.
        real_wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            real_wait()
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                pipe.close()


def test_rapidgzip_reap_closes_stderr_when_the_wait_is_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("archivey.internal.streams.codecs.rapidgzip_child")
    from archivey.internal.streams.codecs import rapidgzip_child

    def interrupted(proc: Any, *, kill: bool = False) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(rapidgzip_child, "reap", interrupted)
    stderr = io.BytesIO()
    with pytest.raises(KeyboardInterrupt):
        rapidgzip_child._reap(object(), stderr)  # type: ignore[arg-type]
    assert stderr.closed
