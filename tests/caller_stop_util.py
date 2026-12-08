"""Helpers for tests that drive archivey internals below a public boundary.

Below a public entry point, a caller's callback error travels wrapped in
``CallerStop`` so that no internal ``except`` can swallow it; the public call
unwraps it. Tests that call internals directly see the carrier.
"""

from __future__ import annotations

import re
from collections.abc import Generator
from contextlib import contextmanager

import pytest

from archivey.internal.caller_stop import CallerStop


@contextmanager
def raises_carried(
    error_type: type[BaseException], match: str | None = None
) -> Generator[pytest.ExceptionInfo[CallerStop]]:
    """Expect a ``CallerStop`` carrying an ``error_type`` (message matching ``match``)."""
    with pytest.raises(CallerStop) as caught:
        yield caught
    error = caught.value.error
    assert isinstance(error, error_type), repr(error)
    if match is not None:
        assert re.search(match, str(error)), str(error)


def carried(held: BaseException | None) -> BaseException:
    """Return the error a held ``CallerStop`` carries."""
    assert isinstance(held, CallerStop), repr(held)
    return held.error
