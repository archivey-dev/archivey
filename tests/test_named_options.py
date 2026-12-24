"""Format options by short name (plugin plan R24, task 2.3d): what an entry's ``options``
promises a later reader of config files."""

from __future__ import annotations

import dataclasses
import enum
import os
import pathlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

import pytest

from archivey import ArchiveyUsageError
from archivey.config import _OPTIONS_CLASSES, RarDecompressor, RarOptions
from archivey.internal import named_options
from archivey.internal.format_table import CORE_FORMATS, load
from archivey.internal.named_options import (
    check_options_class,
    options_from_plain,
    options_to_plain,
)

if TYPE_CHECKING:
    import datetime

_ABS = os.path.abspath("unar-here")


def test_a_name_and_plain_values_build_the_same_object() -> None:
    built = options_from_plain("rar", {"decompressor": "unar", "unar_path": _ABS})
    assert built == RarOptions(decompressor=RarDecompressor.UNAR, unar_path=_ABS)
    name, values = options_to_plain(built)
    assert (name, values) == (
        "rar",
        {"decompressor": "unar", "unrar_path": None, "unar_path": _ABS},
    )
    assert options_from_plain(name, values) == built


def test_an_unknown_name_or_field_is_refused() -> None:
    with pytest.raises(ArchiveyUsageError, match="options named 'zpi'"):
        options_from_plain("zpi", {})
    with pytest.raises(ArchiveyUsageError, match="no field 'unarpath'"):
        options_from_plain("rar", {"unarpath": _ABS})
    with pytest.raises(ArchiveyUsageError):
        options_from_plain("rar", {"decompressor": "winrar"})
    with pytest.raises(ArchiveyUsageError, match="No format names"):
        options_to_plain(_Plain())


def test_every_options_class_of_core_s_has_a_name() -> None:
    paths = [e.options for e in CORE_FORMATS if e.options is not None]
    names = [name for name, _ in paths]
    assert len(names) == len(set(names))
    classes = [load(path) for _, path in paths]
    assert classes == list(_OPTIONS_CLASSES)
    for cls in classes:
        assert check_options_class(cls) is cls


@dataclasses.dataclass(frozen=True)
class _Plain:
    text: str | None = None
    count: int = 1
    choice: Literal["a", "b"] = "a"
    named: RarDecompressor = RarDecompressor.AUTO
    path: str | pathlib.Path | os.PathLike[str] = ""


@dataclasses.dataclass(frozen=True)
class _Callback:
    on_start: Callable[[], None] | None = None


@dataclasses.dataclass(frozen=True)
class _Group:
    names: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class _NoDefault:
    count: int


@dataclasses.dataclass
class _Mutable:
    count: int = 1


class _Pair(enum.Enum):
    A = (1, 2)


@dataclasses.dataclass(frozen=True)
class _EnumOfTuples:
    pair: _Pair = _Pair.A


@dataclasses.dataclass(frozen=True)
class _CheckerOnly:
    when: datetime.date | None = None


class _Level(enum.Enum):
    LOW = 1
    HIGH = 2


@dataclasses.dataclass(frozen=True)
class _Shapes:
    level: _Level | bool = False
    count: int | None = None
    ratio: float = 1.0
    text: str = ""
    named: RarDecompressor | None = None
    root: pathlib.Path | None = None
    base: os.PathLike[str] | None = None


@dataclasses.dataclass(frozen=True)
class _ChoiceOrText:
    named: RarDecompressor | str = ""


@dataclasses.dataclass(frozen=True)
class _ChoiceOrNumber:
    level: _Level | int = 0


@dataclasses.dataclass(frozen=True)
class _ChoiceOrPath:
    named: RarDecompressor | pathlib.Path = RarDecompressor.AUTO


@pytest.mark.parametrize(
    "options",
    [
        _Shapes(),
        _Shapes(level=True),
        _Shapes(level=_Level.LOW, count=1, ratio=0.5),
        _Shapes(text="unar", named=RarDecompressor.UNAR, root=pathlib.Path("a/b")),
        _Shapes(base=pathlib.Path("a/b")),
    ],
)
def test_each_shape_a_field_may_have_reads_back_equal(
    options: _Shapes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(named_options, "_options_classes", lambda: {"toy": "toy"})
    monkeypatch.setattr(named_options, "load", lambda path: _Shapes)
    name, values = options_to_plain(options)
    built = options_from_plain(name, values)
    assert built == options
    # ``True == 1``, so equality alone would not tell a number from a boolean.
    assert repr(built) == repr(options)


@dataclasses.dataclass(frozen=True)
class _Derived:
    size: int = 1
    count: int = dataclasses.field(init=False, default=1)


@dataclasses.dataclass(frozen=True)
class _Unwritten:
    size: int = 1
    scale: dataclasses.InitVar[int] = 1


@dataclasses.dataclass(frozen=True, init=False)
class _Required:
    size: int = 1

    def __init__(self, size: int) -> None:
        object.__setattr__(self, "size", size)


def test_an_options_class_declares_plain_fields() -> None:
    assert check_options_class(_Plain) is _Plain


@pytest.mark.parametrize(
    ("cls", "match"),
    [
        (_Callback, "_Callback.on_start"),
        (_Group, "_Group.names"),
        (_ChoiceOrText, "_ChoiceOrText.named .* could not be told"),
        (_ChoiceOrNumber, "_ChoiceOrNumber.level .* could not be told"),
        (_ChoiceOrPath, "_ChoiceOrPath.named .* could not be told"),
        (_EnumOfTuples, "_EnumOfTuples.pair"),
        (_CheckerOnly, "_CheckerOnly declares .*datetime.*TYPE_CHECKING"),
        (_NoDefault, "no default"),
        (_Derived, r"_Derived\(\) has to take .*'count'"),
        (_Unwritten, r"_Unwritten\(\) has to take .*'scale'"),
        (_Required, r"_Required\(\) has to take .*'size'"),
        (_Mutable, "frozen dataclass"),
        (object, "frozen dataclass"),
    ],
)
def test_an_options_class_that_text_cannot_hold_is_refused(
    cls: type, match: str
) -> None:
    with pytest.raises(ArchiveyUsageError, match=match):
        check_options_class(cls)
