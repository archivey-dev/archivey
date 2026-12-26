"""``ArchiveyConfig(format_options=[...])``: the settings of one format, in its own class.

The maintainer ruled on 2026-11-27 (plugin plan R24) that a format's settings live in
one frozen options class per format, passed in ``format_options`` with at most one
object per class, and that ZIP and RAR use the same shape as plugins.
"""

from __future__ import annotations

import dataclasses
import os
import warnings

import pytest

import archivey
from archivey import ArchiveyConfig, ArchiveyUsageError
from archivey.config import RarDecompressor, RarOptions
from archivey.internal.config import format_options_of

_ABS = os.path.abspath("unrar-here")


@dataclasses.dataclass(frozen=True)
class _PluginOptions:
    x: int = 1


def test_a_config_without_options_gives_each_class_its_defaults() -> None:
    config = ArchiveyConfig()
    assert config.format_options == ()
    assert format_options_of(config, RarOptions) == RarOptions()
    assert RarOptions().decompressor is RarDecompressor.AUTO
    assert RarOptions().unrar_path is None
    assert RarOptions().unar_path is None


def test_the_callers_object_is_the_one_a_reader_gets() -> None:
    rar = RarOptions(decompressor="unar", unar_path=_ABS)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        config = ArchiveyConfig(format_options=[rar, _PluginOptions(x=3)])
    assert config.format_options == (rar, _PluginOptions(x=3))
    assert format_options_of(config, RarOptions) is rar
    assert rar.decompressor is RarDecompressor.UNAR
    assert format_options_of(config, _PluginOptions) == _PluginOptions(x=3)


def test_two_objects_of_one_class_are_refused() -> None:
    with pytest.raises(ArchiveyUsageError, match="RarOptions"):
        ArchiveyConfig(format_options=[RarOptions(), RarOptions(decompressor="unar")])


def test_an_object_that_is_not_an_options_class_is_refused() -> None:
    with pytest.raises(ArchiveyUsageError, match="format_options"):
        ArchiveyConfig(format_options=[{"decompressor": "unar"}])  # type: ignore[list-item]


def test_the_options_classes_check_their_fields() -> None:
    with pytest.raises(ArchiveyUsageError, match="decompressor"):
        RarOptions(decompressor="sometimes")  # type: ignore[arg-type]
    with pytest.raises(ArchiveyUsageError, match="unrar_path"):
        RarOptions(unrar_path="relative/unrar")


def test_a_copy_of_a_config_with_options_does_not_warn() -> None:
    config = ArchiveyConfig(format_options=[RarOptions(decompressor="unar")])
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        copy = dataclasses.replace(config, read_link_targets=False)
    assert format_options_of(copy, RarOptions).decompressor is RarDecompressor.UNAR


@dataclasses.dataclass
class _MutableOptions:
    x: int = 1


class _RarOptionsSubclass(RarOptions):
    pass


@pytest.mark.parametrize(
    "item",
    [
        archivey.config.ListingLimits(max_members=5),
        _MutableOptions(),
        _RarOptionsSubclass(decompressor="unar"),
    ],
    ids=["archivey-config-class", "mutable-dataclass", "options-subclass"],
)
def test_an_object_no_reader_would_read_is_refused(item: object) -> None:
    with pytest.raises(ArchiveyUsageError, match="format_options"):
        ArchiveyConfig(format_options=[item])


def test_a_plugins_frozen_options_class_is_taken_and_hashable() -> None:
    config = ArchiveyConfig(format_options=[_PluginOptions(x=2)])
    hash(config)
    assert format_options_of(config, _PluginOptions) == _PluginOptions(x=2)


@dataclasses.dataclass(frozen=True)
class _ListOptions:
    names: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class _PlainOptions:
    text: str = "a"
    number: float = 1.5
    count: int = 2
    flag: bool = True
    choice: RarDecompressor = RarDecompressor.AUTO
    path: os.PathLike[str] | None = None
    unset: str | None = None


def test_an_options_field_that_is_not_a_plain_value_is_refused() -> None:
    with pytest.raises(ArchiveyUsageError, match="names"):
        ArchiveyConfig(format_options=[_ListOptions(names=["a"])])


def test_every_plain_value_is_taken() -> None:
    import pathlib

    options = _PlainOptions(path=pathlib.Path(_ABS))
    config = ArchiveyConfig(format_options=[options])
    assert format_options_of(config, _PlainOptions) is options
    hash(config)
