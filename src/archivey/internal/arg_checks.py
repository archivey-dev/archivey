"""Type validation for the public arguments that carry an object, not an enum.

This module holds the reusable half of the object-argument refusals. The rest live
beside their arguments:

* :mod:`archivey.internal.format_args` — ``format=``, which *coerces* rather than
  only refusing: ``format="zip"`` resolves to ``ArchiveFormat.ZIP``, and only an
  unrecognised value is an ``ArchiveyUsageError``.
* :mod:`archivey.config` — ``ArchiveyConfig``'s own fields, and the ``__post_init__``
  of each ``*Limits`` dataclass (``DetectionBudget`` in
  :mod:`archivey.detection_cost` too), which call :func:`check_limit_fields` here
* :mod:`archivey.internal.selection` — ``members=``
* :mod:`archivey.internal.password` — ``password=``
* :meth:`archivey.reader.ArchiveReader.open` — the member argument (needs the
  reader to tell "wrong type" from "not this reader's member")

What this module covers: ``config=``, ``limits=``, ``encoding=``, ``extract_all``'s
``dest``, the ``on_progress=`` / ``filter=`` callbacks, the numeric limit fields, the
empty string as a path, and the ``source`` refusals (``require_source``,
``reject_source``, ``raise_if_text_stream``, ``raise_if_write_only_stream``). There is
no useful conversion from a wrong one of these, so the answer is an error.

Every check answers with :class:`~archivey.ArchiveyUsageError`, which sits outside
``ArchiveyError`` (ADR 0012) so a caller's ``except ArchiveyError`` cannot swallow a
caller bug. The class raised is one of its two private subclasses, so the error is also
a ``TypeError`` (wrong type) or a ``ValueError`` (a right type whose value is refused:
a ``str`` that names no usable codec, a negative or non-finite limit, an empty path),
as DR-15 asks.

What this module is for is narrower than "validate everything". The error contract
already permits a short list of raw exceptions to reach a caller — ``KeyError`` for
an unknown member name, ``TypeError`` for ``len()``/``in``, ``io.UnsupportedOperation``
for an unsupported ``seek``, ``ValueError`` for I/O on a closed stream, and ``OSError``
unchanged. Those stay. What does not is an exception that crosses the boundary
**naming a private attribute of ours**: ``'str' object has no attribute
'diagnostic_policy'`` tells the caller who passed ``config="strict"`` nothing about
what they did wrong, and leaks an internal field name while failing to. That is the
"no internal leakage" rule in ``CONTRIBUTING.md``, and it is the shape every check
here exists to close.

The checks run at the **entry point**, not at the point of use. On ``config=`` that is
a message-quality choice; on ``limits=`` and the ``*Limits`` field types it is load
bearing, because the attribute those arguments are missing is not read until the
listing or the extraction is already under way.
"""

from __future__ import annotations

import codecs
import errno
import math
import os
import re
from dataclasses import fields
from typing import TYPE_CHECKING, NoReturn, cast

from archivey.exceptions import _UsageTypeError, _UsageValueError
from archivey.internal.name_encoding import AUTO
from archivey.internal.remote import display_url, is_open_file
from archivey.internal.streams import streamtools

if TYPE_CHECKING:
    from pathlib import Path

    from _typeshed import DataclassInstance

__all__ = [
    "check_byte_cap",
    "check_callable",
    "check_config",
    "check_dest",
    "check_encoding",
    "check_extraction_limits",
    "check_instance",
    "check_limit",
    "check_limit_fields",
    "check_path_not_empty",
    "describe_value",
    "raise_if_text_stream",
    "raise_if_write_only_stream",
    "refuse_url_string",
    "reject_source",
    "require_source",
]


# A scheme has two characters or more, so a Windows drive is not one. An fsspec chain
# can begin with a protocol alone: ``simplecache::https://…``.
_URL_START = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9+.-]+::)*[A-Za-z][A-Za-z0-9+.-]+://",
)


def describe_value(value: object, *, expected: type | None = None) -> str:
    """Render ``value`` for a usage-error message: the value, then its type.

    A class object is described as the class rather than as an instance of ``type``,
    because ``config=ArchiveyConfig`` (the constructor, unparenthesised) is a common
    enough slip that the message should name it back. The "did you mean" hint is
    offered only when ``expected`` says an instance of that class would have been
    accepted: suggesting ``ListingLimits()`` to a caller who passed ``ListingLimits``
    where an ``ExtractionLimits`` belongs sends them to a second usage error.
    """
    if isinstance(value, type):
        if expected is not None and issubclass(value, expected):
            return (
                f"the {value.__name__} class itself (did you mean {value.__name__}()?)"
            )
        return f"the {value.__name__} class itself"
    if value is None:
        return "None"
    return f"{value!r} ({type(value).__name__})"


def check_instance(
    value: object,
    expected: type,
    *,
    call: str,
    allow_none: bool = True,
) -> None:
    """Raise ``ArchiveyUsageError`` unless ``value`` is an ``expected`` instance.

    ``allow_none`` covers the arguments whose default is ``None``, meaning "use the
    library default". It is not the common case: ``ArchiveyConfig``'s own fields all
    have real defaults, so ``None`` there is a wrong value rather than a
    way of asking for one.
    """
    if isinstance(value, expected) or (value is None and allow_none):
        return
    raise _UsageTypeError(
        f"{call} takes {_article(expected.__name__)} {expected.__name__}"
        f"{' or None' if allow_none else ''}, "
        f"but got {describe_value(value, expected=expected)}."
    )


def check_bool(value: object, *, call: str) -> None:
    """Raise ``ArchiveyUsageError`` (a ``TypeError``) unless ``value`` is a ``bool``.

    A string such as ``"false"`` is truthy, so a plain truth test would read it as
    ``True``: a flag loaded from text would silently switch a mode on.
    """
    check_instance(value, bool, call=call, allow_none=False)


def check_byte_cap(value: object, *, call: str) -> None:
    """Raise ``ArchiveyUsageError`` unless ``value`` is an ``int`` of at least 0.

    ``True`` is refused though it is an ``int``: it would be a cap of one byte.
    """
    if isinstance(value, bool):
        raise _UsageTypeError(f"{call} takes an int, but got {describe_value(value)}.")
    check_instance(value, int, call=call, allow_none=False)
    if cast(int, value) < 0:
        raise _UsageValueError(f"{call} must be at least 0, but got {value}.")


def check_config(value: object, *, call: str) -> None:
    """Validate a ``config=`` argument, and the format names its policy lists.

    Deferred import: :mod:`archivey.config` imports :mod:`archivey.diagnostics`, and
    this module is reached from the internals that both of those sit above.
    """
    from archivey.config import ArchiveyConfig

    check_instance(value, ArchiveyConfig, call=call)
    if isinstance(value, ArchiveyConfig):
        value.formats._check_names(call)


def check_extraction_limits(value: object, *, call: str) -> None:
    """Validate a ``limits=`` argument. Deferred import, as in :func:`check_config`."""
    from archivey.config import ExtractionLimits

    check_instance(value, ExtractionLimits, call=call)


def check_callable(value: object, *, call: str) -> None:
    """Raise ``ArchiveyUsageError`` unless ``value`` is callable or ``None``.

    A non-callable here is otherwise found only when the first member is reported,
    which on ``on_progress=`` means after output has already been written.
    """
    if value is None or callable(value):
        return
    raise _UsageTypeError(
        f"{call} takes a callable or None, but got {describe_value(value)}."
    )


def check_dest(value: object, *, call: str) -> str:
    """Return ``value`` as a ``str`` path, or raise ``ArchiveyUsageError``.

    ``Path(0)`` would otherwise raise ``expected str, bytes or os.PathLike object, not
    int``, which names neither the call nor the argument. The resolved value is checked,
    not the protocol: a path-like whose ``__fspath__`` returns bytes (which ``os`` and
    ``shutil`` accept) makes ``Path()`` fail the same way.

    The caller uses the returned ``str`` for every later check and for ``Path()``, so
    a path-like whose ``__fspath__`` returns ``""`` reaches the empty-path check as
    ``""`` rather than as an object that check cannot see into.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, os.PathLike):
        try:
            resolved = os.fspath(value)
        except TypeError:  # ``__fspath__`` returned neither str nor bytes
            resolved = None
        if isinstance(resolved, str):
            return resolved
    raise _UsageTypeError(
        f"{call} takes a directory path (str or Path), but got {describe_value(value)}."
    )


def check_encoding(value: object, *, call: str) -> None:
    """Raise ``ArchiveyUsageError`` unless ``value`` is ``None``, ``"auto"`` (guess the
    codec, ``name_encoding.AUTO``) or the name of a usable byte codec.

    This check is about a *value* rather than a type, and it is worth the lookup
    because, unchecked, the three ways of getting it wrong would each fail differently
    and none would name the argument:

    * an unregistered name (``"utf8-"``, a typo) would raise ``LookupError``;
    * a text-only codec (``"rot13"``, ``"base64"``) would raise a different
      ``LookupError``, several frames further in, only once a name was decoded;
    * a non-string (``0``) would be **silently ignored** and the backend would
      auto-detect.

    ``codecs.lookup`` resolves aliases, so the check accepts exactly what the decode
    later accepts. The ``_is_text_encoding`` flag is what ``bytes.decode`` itself tests
    — a codec without it transforms text and cannot decode a member name.
    """
    if value is None or value == AUTO:
        return
    if not isinstance(value, str):
        raise _UsageTypeError(
            f"{call} takes a codec name as a str, 'auto' or None, but got {describe_value(value)}."
        )
    advice = (
        "Pass a codec name such as 'utf-8', 'cp437' or 'latin-1', 'auto' to guess it "
        "from the archive's names, or None for the format's own fallback."
    )
    try:
        info = codecs.lookup(value)
    except (LookupError, ValueError):
        # A NUL or a lone surrogate in the name is a ``ValueError`` of the lookup's own.
        raise _UsageValueError(
            f"{call} got {value!r}, which is not a codec Python knows. {advice}"
        ) from None
    if not info._is_text_encoding:
        raise _UsageValueError(
            f"{call} got {value!r}, which is a byte-to-byte transform rather than a "
            f"character encoding, so it cannot decode a member name. {advice}"
        )


# The source refusals live in ``streamtools``, which imports nothing from archivey and
# so raises a plain ``TypeError``. These wrappers re-raise the same message as the
# usage error, for the entry points that refuse a caller's ``source``.


def require_source(obj: object) -> None:
    """:func:`streamtools.require_source`, raising the usage error.

    An ``fsspec.core.OpenFile`` is a source too (:mod:`archivey.internal.remote`).
    """
    if is_open_file(obj):
        return
    try:
        streamtools.require_source(obj)
    except TypeError as exc:
        raise _UsageTypeError(str(exc)) from None


def reject_source(obj: object) -> NoReturn:
    """:func:`streamtools.reject_source`, raising the usage error."""
    try:
        streamtools.reject_source(obj)
    except TypeError as exc:
        raise _UsageTypeError(str(exc)) from None


def raise_if_text_stream(obj: object) -> None:
    """:func:`streamtools.raise_if_text_stream`, raising the usage error."""
    try:
        streamtools.raise_if_text_stream(obj)
    except TypeError as exc:
        raise _UsageTypeError(str(exc)) from None


def raise_if_write_only_stream(obj: object) -> None:
    """:func:`streamtools.raise_if_write_only_stream`, raising the usage error."""
    try:
        streamtools.raise_if_write_only_stream(obj)
    except TypeError as exc:
        raise _UsageTypeError(str(exc)) from None


def _article(name: str) -> str:
    return "an" if name[:1].upper() in "AEIOU" else "a"


def check_limit(
    value: object,
    *,
    cls: str,
    field_name: str,
    allow_float: bool = False,
    allow_none: bool = True,
) -> None:
    """Validate one numeric limit field at construction.

    The guards these fields drive are all comparisons, so a wrong-typed one is not
    found until something is actually being counted — ``ListingLimits(max_members="x")``
    would build fine and then fail mid-listing as ``TypeError: '>' not supported
    between instances of 'int' and 'str'``, naming neither the field nor the class. A
    limit is a promise about a future operation; checking it where the caller wrote it
    is the only place the message can still name what they wrote.

    ``bool`` is refused explicitly: it is an ``int`` subclass, so ``max_members=True``
    would otherwise pass and cap the listing at one member. The type test is spelled
    out per branch rather than parameterised, because a parameterised ``isinstance``
    narrows nothing and leaves the comparison below unprovable.

    Two further shapes are refused for the same reason the wrong type is, namely that
    they switch a guard off silently rather than loudly:

    * ``allow_none=False`` for a field that is not ``| None``. ``None`` reads as
      "disable this guard" on every other field, but ``ratio_activation_threshold``
      is read unconditionally, so a ``None`` there is a ``TypeError`` during the
      extraction rather than a disabled guard.
    * a NaN or an infinity on a float field. Every comparison against a NaN is false
      and nothing ever exceeds an infinity, so ``max_ratio=float("nan")`` constructs,
      extracts, and enforces nothing. ``None`` is the way to say that on purpose.
    """
    if value is None:
        if allow_none:
            return
        raise _UsageTypeError(
            f"{cls}.{field_name} is not optional and takes "
            f"{'a number' if allow_float else 'an int'}, but got None."
        )
    if isinstance(value, bool):
        number: int | float | None = None
    elif isinstance(value, int) or (allow_float and isinstance(value, float)):
        number = value
    else:
        number = None

    if number is None:
        raise _UsageTypeError(
            f"{cls}.{field_name} takes {'a number' if allow_float else 'an int'}"
            f"{' or None' if allow_none else ''}, but got {describe_value(value)}."
        )
    if isinstance(number, float) and not math.isfinite(number):
        raise _UsageValueError(
            f"{cls}.{field_name} takes a finite number, but got {value!r}. A NaN "
            f"compares false against everything and an infinity is never exceeded, so "
            f"either one would leave this guard switched off without saying so; pass "
            f"None if that is what you want."
        )
    if number < 0:
        raise _UsageValueError(
            f"{cls}.{field_name} cannot be negative, but got {value!r}."
            + (" Pass None to disable this guard." if allow_none else "")
        )


def check_count(value: object, *, call: str, allow_none: bool = True) -> None:
    """Refuse an argument that takes an int of zero or more, or ``None`` where
    ``allow_none``, given anything else; ``call`` names it as the caller wrote it."""
    if value is None and allow_none:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise _UsageTypeError(
            f"{call} takes an int{' or None' if allow_none else ''}, "
            f"but got {describe_value(value)}."
        )
    if value < 0:
        raise _UsageValueError(f"{call} cannot be negative, but got {value!r}.")


# The annotations a limits field may have, as (allow_float, allow_none).
_LIMIT_ANNOTATIONS: dict[str, tuple[bool, bool]] = {
    "int": (False, False),
    "int | None": (False, True),
    "float | None": (True, True),
}


def check_limit_fields(limits: DataclassInstance, *, cls: str) -> None:
    """Run :func:`check_limit` on every field of a limits dataclass, in field order.

    The limits dataclasses are ``ExtractionLimits``, ``ListingLimits``,
    ``DecoderLimits``, ``SpoolLimits``, ``SalvageLimits`` (all in
    :mod:`archivey.config`) and ``DetectionBudget`` (:mod:`archivey.detection_cost`).
    This module is a leaf, so both can import it: ``config`` imports
    ``detection_cost``, so the check cannot live in ``config``.

    ``allow_float`` and ``allow_none`` come from the field's annotation (a string,
    under ``from __future__ import annotations``), which must be one of
    ``_LIMIT_ANNOTATIONS``. ``cls`` is passed in rather than read from
    ``type(limits)``, so a user subclass still gets the documented class in the message.
    """
    for f in fields(limits):
        flags = _LIMIT_ANNOTATIONS.get(str(f.type))
        if flags is None:
            raise AssertionError(
                f"{cls}.{f.name} is annotated {f.type!r}, which check_limit_fields "
                f"does not know; spell it as one of {sorted(_LIMIT_ANNOTATIONS)}."
            )
        allow_float, allow_none = flags
        check_limit(
            getattr(limits, f.name),
            cls=cls,
            field_name=f.name,
            allow_float=allow_float,
            allow_none=allow_none,
        )


def refuse_url_string(source: str | Path) -> None:
    """Raise ``FileNotFoundError`` for a string that is a URL and no local path.

    A string is always a local path, so a URL fails as a missing file, and ``Path``
    folds its ``//`` into ``/``. The error says how to open it instead, and shows
    the URL without its secrets (:func:`_url_without_secrets`).
    A ``Path`` is not looked at: it has lost its ``//``.
    """
    if (
        isinstance(source, str)
        and _URL_START.match(source) is not None
        and not os.path.lexists(source)
    ):
        raise FileNotFoundError(
            errno.ENOENT,
            "No such local file: a string is read as a local path, so to read a URL "
            "pass fsspec.open(url)",
            _url_without_secrets(source),
        )


def _url_without_secrets(url: str) -> str:
    """``url`` without its credentials, query and fragment, whatever its scheme: a
    mistyped ``htps://`` can hold a signature too.

    In an fsspec chain (``zip://a::https://…``) nothing tells a ``::`` between two links
    from one inside a password or a query. So a chain that can hold a secret, one with
    an ``@``, ``?`` or ``#``, is shown up to its first ``://`` only.
    """
    start, sep, _ = url.partition("://")
    if "::" not in url[len(start) :]:
        head, chained, link = url.rpartition("::")
        return head + chained + re.split("[?#]", display_url(link), maxsplit=1)[0]
    if any(mark in url for mark in "@?#"):
        return f"{start}{sep}..."
    return url


def check_path_not_empty(value: object, *, call: str) -> None:
    """Raise ``ArchiveyUsageError`` (also a ``ValueError``) if ``value`` is ``""``.

    ``Path("")`` is ``Path(".")``, so an empty string (typically an unset environment
    variable) would otherwise name the current directory: a source opens it as a
    directory archive and a destination extracts into it. ``open("")`` raises too.
    Only ``str`` is checked; an empty ``Path`` cannot be told apart from ``Path(".")``.
    """
    if isinstance(value, str) and not value:
        raise _UsageValueError(
            f"{call} got an empty path; an empty string would name the current "
            f'directory. Pass "." to mean the current directory.'
        )
