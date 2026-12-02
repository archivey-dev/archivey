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
the application (see the ``logging`` spec). The handlers the application installs are
its code, as a callback is: each logger here hands its records to them inside
:class:`~archivey.internal.callback_scope.user_callback`, so an exception out of a
handler is the caller's, and code that recovers from archivey's own limits lets it
through (review C13, C21 on #1889).
"""

import logging

from archivey.internal.callback_scope import user_callback


def _named(name: str) -> logging.Logger:
    """The logger ``name``, whose handlers run as a caller's callback."""
    logger = logging.getLogger(name)
    handle = logger.handle

    def handle_as_callback(record: logging.LogRecord) -> None:
        with user_callback():
            handle(record)

    # On this one logger object, which every getLogger(name) returns.
    setattr(logger, "handle", handle_as_callback)  # noqa: B010
    return logger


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
