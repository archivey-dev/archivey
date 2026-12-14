"""The logger hierarchy lives in ``archivey.internal.logs``; nothing else types a name."""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from pathlib import Path

import pytest

import archivey
from archivey.internal import logs
from archivey.internal.diagnostics_collector import (
    DiagnosticCollector,
    resolve_collector,
)

_SRC = Path(archivey.__file__).parent

# The only sites allowed to name a logger themselves (see the ``logs`` docstring).
_ALLOWED = {
    # The CLI installs its handler on the root.
    ("cli/logging_config.py", "archivey"),
    # streamtools imports nothing from archivey, by design.
    ("internal/streams/streamtools/binaryio.py", "archivey.streams"),
    # Worker modules load in a decoder child without archivey's package.
    ("internal/streams/codecs/snappy_worker.py", "archivey.streams"),
    ("internal/streams/codecs/lzop_worker.py", "archivey.streams"),
}


def test_no_module_hand_types_an_archivey_logger_name() -> None:
    found: set[tuple[str, str]] = set()
    pattern = re.compile(r"""getLogger\(\s*["'](archivey[^"']*)["']""")
    # Any other argument (``__name__``, a variable) also names a logger by hand.
    other = re.compile(r"""getLogger\((?!\s*["']archivey)""")
    for path in _SRC.rglob("*.py"):
        rel = path.relative_to(_SRC).as_posix()
        if rel == "internal/logs.py":
            continue
        text = path.read_text(encoding="utf-8")
        found.update((rel, name) for name in pattern.findall(text))
        found.update((rel, "<not a literal>") for _ in other.findall(text))
    assert found == _ALLOWED


def test_the_streamtools_logger_is_the_hierarchy_logger() -> None:
    from archivey.internal.streams.streamtools import binaryio

    assert binaryio.logger is logs.streams


def test_diagnostic_warnings_go_to_the_logs_diagnostics_logger() -> None:
    assert DiagnosticCollector()._logger is logs.diagnostics
    assert logs.diagnostics.name == "archivey.diagnostics"


def test_the_fallback_collector_logs_its_call_site(
    caplog: pytest.LogCaptureFixture,
) -> None:
    real = DiagnosticCollector()
    with caplog.at_level(logging.DEBUG, logger="archivey.diagnostics"):
        assert resolve_collector(real) is real
        assert caplog.records == []
        fallback = resolve_collector(None)

    assert fallback is not real
    (record,) = caplog.records
    assert record.levelno == logging.DEBUG
    assert "library default policy" in record.getMessage()
    # stacklevel=2: the record names the site that dropped the collector.
    assert record.pathname == __file__


_LOGGER_NAMES = [
    "archivey.detection",
    "archivey.normalization",
    "archivey.extraction",
    "archivey.backends",
    "archivey.streams",
    "archivey.integrity",
    "archivey.diagnostics",
]


@pytest.mark.parametrize("name", _LOGGER_NAMES)
def test_archivey_leaves_the_applications_logger_objects_as_they_are(
    name: str,
) -> None:
    """archivey sets nothing on the logger objects every ``getLogger(name)``
    shares (review C24 on #1889)."""
    logger = logging.getLogger(name)
    assert "handle" not in vars(logger)
    assert type(logger).handle is logging.Logger.handle


def test_archivey_imports_under_an_applications_logger_class() -> None:
    """An application may install its own ``Logger`` class before it imports
    archivey, one whose ``handle`` cannot be set included (review C24 on #1889)."""
    code = """
import logging

class AppLogger(logging.Logger):
    @property
    def handle(self):
        return super().handle

logging.setLoggerClass(AppLogger)
from archivey import open_archive
print("ok")
"""
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


def test_a_scoped_logger_record_names_archiveys_call_site(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A record names the site that logged: ``funcName`` and ``pathname``."""
    with caplog.at_level(logging.WARNING, logger="archivey.backends"):
        logs.backends.warning("here")
    (record,) = caplog.records
    assert record.pathname == __file__
    assert record.funcName == "test_a_scoped_logger_record_names_archiveys_call_site"
