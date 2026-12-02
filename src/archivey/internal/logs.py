"""The archivey logger hierarchy — the single source of truth for logger names.

Modules import the named logger they need from here (e.g.
``from archivey.internal.logs import normalization as logger``) rather than calling
``logging.getLogger("archivey.normalization")`` with a hand-typed string, so the
hierarchy is defined in exactly one place and importing any module establishes it.

Two sites name a logger themselves, on purpose: the CLI configures the root
``archivey`` logger to install its handler, and ``streams.streamtools`` stays free of
archivey imports so it could be lifted out as its own library, so it spells
``archivey.streams`` itself. ``tests/test_logs.py`` fails on any other hand-typed name.

The library never installs handlers, levels, or formatters — that is left entirely to
the application (see the ``logging`` spec). Whatever a logging call
runs is the application's code, as a callback is: its record factory, its filters and
its handlers. So each logger here is a :class:`_CallersCode` adapter over the named
logger, which makes the whole call inside
:class:`~archivey.internal.callback_scope.user_callback`: an exception out of it is the
caller's, and code that recovers from archivey's own limits lets it through (review
C13, C21, C24 on #1889). The logger object every ``getLogger(name)`` shares is left as
the application made it.
"""

from __future__ import annotations

import logging
from typing import Any

from archivey.internal.callback_scope import user_callback
from archivey.internal.overrides import override
from archivey.internal.streams.streamtools import binaryio

# What archivey's code takes as a logger: one of the adapters here, or a plain logger,
# whose call the taker scopes itself.
LoggerLike = logging.Logger | logging.LoggerAdapter[logging.Logger]


class _CallersCode(logging.LoggerAdapter[logging.Logger]):
    """A logger whose every call runs as a caller's callback (module docstring)."""

    @override
    def log(self, level: int, msg: object, *args: Any, **kwargs: Any) -> None:
        if not self.isEnabledFor(level):
            return
        # This frame is not the logging module's, so the record would name it: one
        # more frame up names the site that logged.
        kwargs["stacklevel"] = kwargs.get("stacklevel", 1) + 1
        with user_callback():
            self.logger.log(level, msg, *args, **kwargs)


def _named(name: str) -> _CallersCode:
    """The logger ``name``, whose calls run as a caller's callback."""
    return _CallersCode(logging.getLogger(name))


detection = _named("archivey.detection")
normalization = _named("archivey.normalization")
extraction = _named("archivey.extraction")
backends = _named("archivey.backends")
streams = _named("archivey.streams")
# Used by the decompressed-output digest verification stage to warn when an expected
# digest cannot be checked (unknown algorithm, or its backend is not installed).
integrity = _named("archivey.integrity")
# The default logger for a diagnostic's WARNING projection. Most emit sites name a
# subsystem logger instead (``streams``, ``normalization``, ``integrity``, ...), and
# their diagnostics are logged there.
diagnostics = _named("archivey.diagnostics")

# streamtools imports nothing of archivey's, so it names its logger itself; archivey
# hands it the scoped one.
binaryio.logger = streams
