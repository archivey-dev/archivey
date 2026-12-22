"""Format options by name: ``("rar", {"decompressor": "unar"})`` for
``RarOptions(decompressor=RarDecompressor.UNAR)``, and back.

A format's settings are a frozen dataclass of plain values, and its entry in the format
table names the class (plugin plan, ruling R24). Nothing in archivey reads settings from
text yet. The two rules keep it possible: a config file, or the command line, can name a
format's options without importing its reader. An unknown name or field is refused when
it is read.
"""

from __future__ import annotations

import dataclasses
import inspect
import os
import pathlib
import types
import typing
from collections.abc import Iterator, Mapping
from enum import Enum
from typing import Any, Literal, Union, cast

from archivey.exceptions import _UsageTypeError, _UsageValueError
from archivey.internal.format_table import CORE_FORMATS, load

PlainValue = str | int | float | bool | None

_PLAIN_TYPES = (str, int, float, type(None))


def _alternatives(hint: object) -> Iterator[object]:
    """The types a field declared as ``hint`` may hold: each member of a union."""
    origin = typing.get_origin(hint)
    if origin is Union or origin is types.UnionType:
        for each in typing.get_args(hint):
            yield from _alternatives(each)
    elif origin is Literal:
        yield from map(type, typing.get_args(hint))
    else:
        yield origin or hint


def _path_type(hint: object) -> type[pathlib.PurePath] | None:
    """What reads text back as a path when ``hint`` is one, else ``None``."""
    if hint is os.PathLike:
        return pathlib.Path
    if isinstance(hint, type) and issubclass(hint, pathlib.PurePath):
        return hint
    return None


def _is_plain(hint: object) -> bool:
    if isinstance(hint, type) and issubclass(hint, Enum):
        # Written as its value, so each member's has to be plain too.
        return all(isinstance(member.value, (str, int, float)) for member in hint)
    return _path_type(hint) is not None or (
        isinstance(hint, type) and issubclass(hint, _PLAIN_TYPES)
    )


def _is_enum(hint: object) -> bool:
    return isinstance(hint, type) and issubclass(hint, Enum)


def _written_types(hint: object) -> set[type]:
    """The types a value declared as ``hint`` has once written: an enum's are its
    members' values', and a path is text."""
    if _is_enum(hint):
        return {type(member.value) for member in cast("type[Enum]", hint)}
    if _path_type(hint) is not None:
        return {str}
    return {cast("type", hint)}


def _is_ambiguous(hint: object) -> bool:
    """Whether a written value may stand for an enum member or for something else."""
    each = list(dict.fromkeys(_alternatives(hint)))
    return any(
        _written_types(one) & _written_types(other)
        for one in filter(_is_enum, each)
        for other in each
        if other is not one
    )


def check_options_class(cls: object) -> type[Any]:
    """``cls``, or ``ArchiveyUsageError`` unless it is a frozen dataclass whose fields
    are all declared to hold plain values and have defaults, and whose constructor takes
    exactly those fields, so that any object of it can be written as text and read back.

    A field declared to take text or a path has to store text, as ``RarOptions`` does:
    the types cannot show that it does, and text is what is read back."""
    if (
        not isinstance(cls, type)
        or not dataclasses.is_dataclass(cls)
        or not cast("Any", cls).__dataclass_params__.frozen
    ):
        raise _UsageTypeError(f"An options class is a frozen dataclass, got {cls!r}.")
    try:
        hints = typing.get_type_hints(cls)
    except NameError as exc:
        raise _UsageTypeError(
            f"{cls.__name__} declares a field with a type its module does not import at "
            f"run time: {exc}. Import it outside TYPE_CHECKING."
        ) from exc
    for field in dataclasses.fields(cls):
        if not all(map(_is_plain, _alternatives(hints[field.name]))):
            raise _UsageTypeError(
                f"{cls.__name__}.{field.name} is declared as {field.type}; an options "
                "field holds text, a number, a boolean, a named choice or a path."
            )
        if _is_ambiguous(hints[field.name]):
            raise _UsageTypeError(
                f"{cls.__name__}.{field.name} is declared as {field.type}; the value of "
                "a named choice could not be told from the other type it takes."
            )
        if (
            field.default is dataclasses.MISSING
            and field.default_factory is dataclasses.MISSING
        ):
            raise _UsageTypeError(
                f"{cls.__name__}.{field.name} has no default; every options field does."
            )
    # Reading back passes each field by name. A field with ``init=False`` has no
    # parameter, and an ``InitVar`` is a parameter that is not written.
    parameters = {
        p.name
        for p in inspect.signature(cls).parameters.values()
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
        and p.default is not p.empty
    }
    if odd := parameters ^ {f.name for f in dataclasses.fields(cls)}:
        raise _UsageTypeError(
            f"{cls.__name__}() has to take each options field by name, with a default, "
            f"and nothing else; the difference is {sorted(odd)}."
        )
    return cls


def _options_classes() -> dict[str, str]:
    """Each short name in the format table, with the path of its class."""
    return dict(e.options for e in CORE_FORMATS if e.options is not None)


def options_from_plain(called: str, values: Mapping[str, object]) -> object:
    """The options object that ``called`` and a mapping of plain values stand for."""
    known = _options_classes()
    if called not in known:
        raise _UsageValueError(
            f"No format has options named {called!r}; the names are {sorted(known)}."
        )
    cls = check_options_class(load(known[called]))
    hints = typing.get_type_hints(cls)
    fields = [f.name for f in dataclasses.fields(cls)]
    given: dict[str, object] = {}
    for key, value in values.items():
        if key not in fields:
            raise _UsageValueError(
                f"The {called!r} options have no field {key!r}; the fields are {fields}."
            )
        given[key] = _from_plain(hints[key], value)
    return cls(**given)


def _from_plain(hint: object, value: object) -> object:
    """``value`` as the enum member, or the path, that ``hint`` says it stands for, or
    as it is: the class checks its own values."""
    each = list(_alternatives(hint))
    for cls in filter(_is_enum, each):
        for member in cast("type[Enum]", cls):
            # By type too: ``True == 1``.
            if type(value) is type(member.value) and value == member.value:
                return member
    if type(value) is str and str not in each:
        for path_type in filter(None, map(_path_type, each)):
            return path_type(value)
    return value


def options_to_plain(options: object) -> tuple[str, dict[str, PlainValue]]:
    """The short name and plain values that :func:`options_from_plain` builds an object
    equal to ``options`` from."""
    for name, path in _options_classes().items():
        if load(path) is type(options):
            return name, {
                f.name: _plain(getattr(options, f.name))
                for f in dataclasses.fields(check_options_class(type(options)))
            }
    raise _UsageTypeError(f"No format names {type(options).__name__} as its options.")


def _plain(value: object) -> PlainValue:
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    assert value is None or isinstance(value, (str, int, float))
    return value
