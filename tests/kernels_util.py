"""Helpers for tests that run a decoding kernel both ways."""

from __future__ import annotations

from typing import Any

import pytest

from archivey.internal import kernels
from archivey.types import OptionalLibrary

_OFF = frozenset({OptionalLibrary.ARCHIVEY_SPEEDUPS})


def use_python_twin(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make kernel ``name`` decode with the Python twin, as if archivey-speedups were
    turned off for every call: in the switch ``kernels.<name>`` that core's call sites
    ask, and in the lookup a plugin's ``speedup(name)`` asks
    (``kernels.decoding_kernels``, through ``kernels.for_plugin``)."""
    real = getattr(kernels, name)

    def twin(excluded: frozenset[OptionalLibrary], *args: Any, **kwargs: Any) -> Any:
        return real(excluded | _OFF, *args, **kwargs)

    monkeypatch.setattr(kernels, name, twin)
    lookup = kernels.decoding_kernels

    def no_package(
        kernel: str, excluded: frozenset[OptionalLibrary], *args: Any, **kwargs: Any
    ) -> Any:
        return lookup(
            kernel, excluded | _OFF if kernel == name else excluded, *args, **kwargs
        )

    monkeypatch.setattr(kernels, "decoding_kernels", no_package)
