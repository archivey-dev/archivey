"""Helpers for tests that run a decoding kernel both ways."""

from __future__ import annotations

from collections.abc import Container
from dataclasses import dataclass
from typing import Any

import pytest

from archivey.internal import kernels
from archivey.internal.excluded_libraries import LibrariesOff
from archivey.internal.overrides import override
from archivey.types import OptionalLibrary


@dataclass(frozen=True)
class _SpeedupsOffToo(Container[str]):
    """The packages ``excluded`` turns off, and archivey-speedups."""

    excluded: LibrariesOff

    @override
    def __contains__(self, module: object) -> bool:
        if not isinstance(module, str):
            return False
        return module == OptionalLibrary.ARCHIVEY_SPEEDUPS or module in self.excluded


def use_python_twin(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make kernel ``name`` decode with the Python twin, as if archivey-speedups were
    turned off for every call: in the switch ``kernels.<name>`` that core's call sites
    ask, and in the lookup a plugin's ``speedup(name)`` asks
    (``kernels.decoding_kernels``, through ``kernels.for_plugin``)."""

    # ``lzx`` has no switch: only the CAB reader, a plugin's, asks for it.
    if (real := getattr(kernels, name, None)) is not None:

        def twin(excluded: LibrariesOff, *args: Any, **kwargs: Any) -> Any:
            return real(_SpeedupsOffToo(excluded), *args, **kwargs)

        monkeypatch.setattr(kernels, name, twin)
    lookup = kernels.decoding_kernels

    def no_package(
        kernel: str, excluded: LibrariesOff, *args: Any, **kwargs: Any
    ) -> Any:
        return lookup(
            kernel,
            _SpeedupsOffToo(excluded) if kernel == name else excluded,
            *args,
            **kwargs,
        )

    monkeypatch.setattr(kernels, "decoding_kernels", no_package)
