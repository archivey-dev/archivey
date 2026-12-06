"""Configs that turn salvage mode on (``ArchiveyConfig(salvage=SalvageLimits())``),
for the salvage tests."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from archivey import ArchiveyConfig
from archivey.config import SalvageLimits

SALVAGE = ArchiveyConfig(salvage=SalvageLimits())
"""The default config with salvage mode on, under the default limits."""


def with_salvage(config: ArchiveyConfig | None, on: bool = True) -> ArchiveyConfig:
    """``config`` (the default config when ``None``) with salvage mode on, or as it is
    when ``on`` is false or its ``salvage`` already holds limits."""
    config = ArchiveyConfig() if config is None else config
    if not on or config.salvage is not None:
        return config
    return replace(config, salvage=SalvageLimits())


def salvage_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Turn a test helper's ``salvage=`` flag into the ``config=`` that
    ``open_archive`` takes, in place, and return ``kwargs``."""
    if kwargs.pop("salvage", False):
        kwargs["config"] = with_salvage(kwargs.get("config"))
    return kwargs
