"""Print every thread's stack where a hung test's worker can be seen dying.

pytest-timeout's thread method (``timeout_method`` in ``pyproject.toml``) prints the
stacks of a test that runs past ``--timeout`` and then ends the process. Under
pytest-xdist that print goes to the worker's terminal writer, which never reaches the
run's output: the run says only ``worker 'gw1' crashed`` and names the test. A hang
seen once in CI then leaves nothing to work from.

This plugin arms :func:`faulthandler.dump_traceback_later` for the same test, a little
before pytest-timeout fires, and points it at a copy of the process's stderr taken at
start-up. A worker's stderr is the run's own, so the stacks reach the CI log. The dump
does not stop the test: pytest-timeout still ends it as before.
"""

from __future__ import annotations

import faulthandler
import os
import sys

import pytest

_fd: int | None = None


def _stderr_fileno() -> int:
    # As pytest's own faulthandler plugin does: if sys.stderr has been replaced by
    # something with no usable file descriptor (older pytest-xdist did this), use the
    # interpreter's original stderr.
    try:
        fileno = sys.stderr.fileno()
    except (AttributeError, ValueError, OSError):
        fileno = -1
    if fileno < 0:
        assert sys.__stderr__ is not None
        fileno = sys.__stderr__.fileno()
    return fileno


def pytest_configure(config: pytest.Config) -> None:
    global _fd
    if _fd is None:
        _fd = os.dup(_stderr_fileno())


def pytest_unconfigure(config: pytest.Config) -> None:
    global _fd
    faulthandler.cancel_dump_traceback_later()
    if _fd is not None:
        os.close(_fd)
        _fd = None


@pytest.hookimpl(optionalhook=True)
def pytest_timeout_set_timer(item: pytest.Item, settings: object) -> None:
    """Arm the dump; return nothing, so pytest-timeout still arms its own timer."""
    timeout = getattr(settings, "timeout", None)
    if not timeout or timeout <= 0 or _fd is None:
        return
    # Before pytest-timeout's own timer, which ends the process.
    faulthandler.dump_traceback_later(max(timeout * 0.9, timeout - 2.0), file=_fd)


@pytest.hookimpl(optionalhook=True)
def pytest_timeout_cancel_timer(item: pytest.Item) -> None:
    faulthandler.cancel_dump_traceback_later()
