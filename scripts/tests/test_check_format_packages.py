"""scripts/ci/check_format_packages.py: which older release of a package it installs."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _script() -> ModuleType:
    path = ROOT / "scripts" / "ci" / "check_format_packages.py"
    spec = importlib.util.spec_from_file_location("check_format_packages", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("version", "oldest"),
    [
        ("0.6.3.dev0", None),
        ("0.7.0.dev0", None),
        # Before 0.7.0 is on PyPI.
        ("0.7.0rc1", None),
        ("0.7.0rc2.dev0", None),
        ("0.7.0", None),
        ("0.7.1.dev0", "0.7.0"),
        ("0.7.1rc1", "0.7.0"),
        ("0.7.10", "0.7.0"),
        ("0.8.0", None),
    ],
)
def test_the_oldest_package_is_one_that_is_released(
    monkeypatch: pytest.MonkeyPatch, version: str, oldest: str | None
) -> None:
    script = _script()
    project = {"project": {"version": version}}
    monkeypatch.setattr(tomllib, "loads", lambda _text: project)
    packages = () if oldest is None else script.PACKAGES
    assert script._oldest() == [f"{package}=={oldest}" for package in packages]
