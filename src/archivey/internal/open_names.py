"""Open name types: a short string a registry gives a meaning to
(``openspec/changes/archive/2026-12-26-plugin-platform`` design.md §2).

:class:`~archivey.ContainerFormat`, :class:`~archivey.StreamFormat` and
:class:`~archivey.types.OptionalLibrary` are strings (:class:`OpenName`).
:class:`~archivey.types.CompressionAlgorithm` is not (:class:`OpenValue`):
``FormatPolicy.exclude`` holds methods beside streams, where ``"xz"`` names one of each.
Each has constants for the names archivey itself ships, and takes any other well-formed
name, such as a plugin's. Building one checks the spelling only: it reads no registry,
so a name from a config file loads where the plugin is missing. Whether anything goes by
the name is asked when a call resolves it (``format_args``, ``FormatPolicy``).

A constant is the only object of its value: ``ContainerFormat("zip") is
ContainerFormat.ZIP``, through ``pickle`` and ``copy`` too, so ``is`` works on the
constants as it did when these were enums. That holds for a constant whose format moved
to a package (:func:`moved_name`) while archivey keeps it. Any other name is compared
with ``==``.
"""

from __future__ import annotations

import functools
import re
import warnings
from collections.abc import Iterator, Mapping
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar

from archivey.exceptions import _UsageTypeError, _UsageValueError
from archivey.internal.enum_args import normalize_spelling, spelling_table
from archivey.internal.overrides import override

if TYPE_CHECKING:
    from typing import Self

_NAME = re.compile(r"[A-Za-z0-9._-]+")

N = TypeVar("N", bound="_Named")


class _CoreName:
    """What :func:`core_name` leaves in a class body for the metaclass to replace."""

    def __init__(self, text: str) -> None:
        self.text = text


def core_name(text: str) -> Any:  # each constant declares its own type
    """A constant of an open name class, in its class body."""
    return _CoreName(text)


class _MovedConstant:
    """A constant whose format left archivey for a package of its own (design.md §2). It
    works for one minor release after that (DR-12a), with a warning at the caller's
    line."""

    def __init__(self, label: str, value: Any, package: str, instead: str) -> None:
        self.value = value
        self.package = package
        self.instead = instead
        self.notice = (
            f"{label} moved to the package {package}, and the next minor release drops "
            f"it from archivey. Use {instead}."
        )

    def __get__(self, instance: object, owner: type | None = None) -> Any:
        self.warn(stacklevel=2)
        return self.value

    def warn(self, *, stacklevel: int) -> None:
        """Give the notice, at the frame ``stacklevel`` counts to from the caller."""
        warnings.warn(self.notice, DeprecationWarning, stacklevel=stacklevel + 1)


def moved_constant(label: str, value: Any, *, package: str, instead: str) -> Any:
    """``value`` as the class attribute ``label``, deprecated: ``package`` has the
    format now, and ``instead`` is what a caller writes. A type checker sees the type
    the class declares for the attribute."""
    return _MovedConstant(label, value, package, instead)


def moved_name(text: str, *, package: str, instead: str) -> Any:
    """:func:`moved_constant` in the body of an open name class, which :func:`core_name`
    constants share. ``text`` is a plugin's name from then on: ``is_core_name`` is
    false for it, and :func:`core_names` leaves it out."""
    return _MovedConstant("", text, package, instead)


def _deprecated(cls: Any, what: str) -> None:
    warnings.warn(
        f"{cls.__name__} is no longer an enum, and {what} will stop working in the "
        f"next minor release. {cls._listing}.",
        DeprecationWarning,
        stacklevel=3,
    )


class _OpenNameType(type):
    """Builds the constants, and keeps what callers did with the enums working for one
    minor release (DR-12a): iteration, ``len()``, ``X["NAME"]``, ``X.__members__``."""

    _core: Mapping[str, Any]
    _constant_names: Mapping[str, str]
    _moved: Mapping[str, Any]
    _moved_values: Mapping[str, Any]

    def __new__(
        mcs, name: str, bases: tuple[type, ...], namespace: dict[str, Any]
    ) -> _OpenNameType:
        texts = {k: v.text for k, v in namespace.items() if isinstance(v, _CoreName)}
        cls: Any = super().__new__(mcs, name, bases, namespace)
        # Not through the constructor, which looks the constants up.
        core = {text: cls._build(text) for text in texts.values()}
        cls._core = MappingProxyType(core)
        cls._constant_names = MappingProxyType({t: k for k, t in texts.items()})
        for constant, text in texts.items():
            setattr(cls, constant, core[text])
        moved = {k: v for k, v in namespace.items() if isinstance(v, _MovedConstant)}
        cls._moved = MappingProxyType(
            {constant: cls._build(v.value) for constant, v in moved.items()}
        )
        # By text, so that the constructor gives a moved constant's own object back.
        cls._moved_values = MappingProxyType({m.value: m for m in cls._moved.values()})
        for constant, v in moved.items():
            label = f"{name}.{constant}"
            again = _MovedConstant(label, cls._moved[constant], v.package, v.instead)
            setattr(cls, constant, again)
        return cls

    def __iter__(cls) -> Iterator[Any]:
        _deprecated(cls, f"iterating over {cls.__name__}")
        return iter(_members(cls).values())

    def __len__(cls) -> int:
        _deprecated(cls, f"len({cls.__name__})")
        return len(_members(cls))

    def __bool__(cls) -> bool:
        return True

    def __getitem__(cls, constant: str) -> Any:
        _deprecated(cls, f"{cls.__name__}[{constant!r}]")
        return _members(cls)[constant]

    @property
    def __members__(cls) -> Mapping[str, Any]:
        _deprecated(cls, f"{cls.__name__}.__members__")
        return _members(cls)


def _members(cls: _OpenNameType) -> dict[str, Any]:
    core = {name: cls._core[text] for text, name in cls._constant_names.items()}
    return {**core, **cls._moved}


class _Named(metaclass=_OpenNameType):
    """What the two bases share; see the module docstring."""

    __slots__ = ()

    _core: ClassVar[Mapping[str, Any]]
    _constant_names: ClassVar[Mapping[str, str]]
    _moved: ClassVar[Mapping[str, Any]]
    _moved_values: ClassVar[Mapping[str, Any]]
    _listing: ClassVar[str] = (
        "archivey.core.list_known_formats() lists the formats, a plugin's included"
    )
    """Where the names are listed, for the notice that the class is no enum."""

    @classmethod
    def _build(cls, text: str) -> Self:
        """An object of the class for ``text``, with no check and no lookup."""
        raise NotImplementedError

    @classmethod
    def _resolve(cls, value: object) -> Self:
        """The constant for ``value``, or a new object once its spelling is checked."""
        if isinstance(value, cls):
            return value
        if not isinstance(value, str) or isinstance(value, _Named):
            raise _UsageTypeError(
                f"{cls.__name__}() takes a name as a string, but got {value!r} "
                f"({type(value).__name__})."
            )
        known = cls._core.get(value) or cls._moved_values.get(value)
        if known is not None:
            return known
        if _NAME.fullmatch(value) is None:
            raise _UsageValueError(
                f"{cls.__name__}() got {value!r}, which is not a well-formed name: use "
                "ASCII letters, digits, '.', '_' and '-'."
            )
        # The text itself: a subclass of ``str`` may print as something else.
        return cls._build(str.__str__(value))

    @property
    def value(self) -> str:
        """The name as a plain string."""
        raise NotImplementedError

    @property
    def name(self) -> str:
        """The constant's name (``SEVEN_Z`` for ``"7z"``), or the name in capitals when
        archivey has no constant for it."""
        return self._constant_names.get(self.value) or self.value.upper()

    @override
    def __repr__(self) -> str:
        constant = self._constant_names.get(self.value)
        if constant is not None:
            return f"{type(self).__name__}.{constant}"
        return f"{type(self).__name__}({self.value!r})"

    @override
    def __reduce__(self) -> tuple[type[Self], tuple[str]]:
        return type(self), (self.value,)

    @override
    def __reduce_ex__(self, protocol: Any, /) -> tuple[type[Self], tuple[str]]:
        return self.__reduce__()


class OpenName(_Named, str):
    """Base of the open name types that are strings, equal to the plain one."""

    __slots__ = ()

    def __new__(cls, value: str) -> Self:
        return cls._resolve(value)

    @classmethod
    @override
    def _build(cls, text: str) -> Self:
        return str.__new__(cls, text)

    @property
    @override
    def value(self) -> str:
        """The name as a plain string."""
        return str.__str__(self)

    @override
    def __str__(self) -> str:
        return str.__str__(self)


class OpenValue(_Named):
    """Base of an open name type that is no string: equal only to its own type."""

    __slots__ = ("_text",)

    _text: str

    def __new__(cls, value: str) -> Self:
        return cls._resolve(value)

    @classmethod
    @override
    def _build(cls, text: str) -> Self:
        self = object.__new__(cls)
        self._text = text
        return self

    @property
    @override
    def value(self) -> str:
        """The name as a plain string."""
        return self._text

    @override
    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented
        return self._text == other._text

    @override
    def __hash__(self) -> int:
        return hash((type(self).__name__, self._text))


def is_core_name(name: _Named) -> bool:
    """Whether archivey has a constant for ``name``: it is not a plugin's."""
    return name.value in name._core


def is_plugin_name(name: object) -> bool:
    """Whether ``name`` is an open name archivey has no constant for."""
    return isinstance(name, _Named) and name.value not in name._core


def core_names(cls: type[N]) -> tuple[N, ...]:
    """The constants of ``cls``, in declaration order."""
    return tuple(cls._core.values())


def core_spellings(cls: type[N]) -> Mapping[str, N]:
    """Normalized spelling to constant, for the value and the constant's name, as
    ``enum_args`` spells an enum's members."""
    return _spellings(cls)


@functools.cache
def _spellings(cls: type[_Named]) -> Mapping[str, Any]:
    return spelling_table(
        fallback=((c.name, c) for c in core_names(cls)),
        preferred=((c.value, c) for c in core_names(cls)),
    )


@functools.cache
def _value_spellings(cls: type[_Named]) -> Mapping[str, Any]:
    return MappingProxyType({normalize_spelling(c.value): c for c in core_names(cls)})


def coerce_name(
    value: object, cls: type[N], *, call: str, param: str, values_only: bool = False
) -> N:
    """``value`` as a ``cls``: one as it is, and a string as the constant it spells in
    any case (``"ZIP"``, ``"SEVEN_Z"``), else as the name written.

    With ``values_only``, a string spells a constant by its value and not by the
    constant's name, for a type whose names something outside archivey gives: ``bzip3``
    is another import name than ``bz3``, which :attr:`OptionalLibrary.BZIP3` holds.
    """
    if isinstance(value, cls):
        return value
    # An ``Enum`` member or another open name may be a string too, and is a mix-up.
    if not isinstance(value, str) or isinstance(value, (Enum, OpenName)):
        raise _UsageTypeError(
            f"{call} takes a {cls.__name__} (or its name as a string) for {param}, but "
            f"got {value!r} ({type(value).__name__})."
        )
    spellings = _value_spellings(cls) if values_only else core_spellings(cls)
    constant = spellings.get(normalize_spelling(value))
    return constant if constant is not None else cls._resolve(value)
