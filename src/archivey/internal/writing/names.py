"""The rules for a member name the caller gives a writer."""

from __future__ import annotations

import re

from archivey.exceptions import (
    UnsupportedFeatureError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.arg_checks import describe_value
from archivey.terminal import quoted

_DRIVE = re.compile(r"[A-Za-z]:[/\\]")


def unsafe_name(name: str) -> str | None:
    """Why ``name`` would lead out of the folder an archive is unpacked in."""
    if name.startswith("/") or _DRIVE.match(name):
        return "it is an absolute path"
    if ".." in name.split("/"):
        return "it holds a '..' part"
    return None


def unsafe_on_windows(name: str) -> str | None:
    """:func:`unsafe_name`, where a backslash separates too."""
    return unsafe_name(name.replace("\\", "/"))


def checked_name(name: object, *, is_dir: bool, call: str, what: str = "name") -> str:
    """``name`` as it is stored: no ``./`` or doubled slash, and a folder's ends in ``/``.

    A name no archive should be given on purpose is refused: one that is empty, holds a
    NUL, is absolute, or climbs with ``..``. Only ``/`` separates. A backslash is stored
    as it is, since it is an ordinary character in a Linux or macOS file name.
    """
    if not isinstance(name, str):
        raise _UsageTypeError(
            f"{call} takes a str name, but got {describe_value(name)}."
        )
    problem = "it holds a NUL character" if "\0" in name else unsafe_name(name)
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if problem is None and not parts:
        problem = "it names nothing"
    if problem is None and name.endswith("/") and not is_dir:
        problem = "only a folder's name ends in '/'"
    if problem is not None:
        raise _UsageValueError(f"{call} refuses the {what} {quoted(name)}: {problem}.")
    return "/".join(parts) + ("/" if is_dir else "")


def encode_name(text: str, *, what: str) -> bytes:
    """``text`` as UTF-8, with the bytes a surrogate escape stands for put back."""
    try:
        return text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        # Not a usage error: the text can come from another archive.
        raise UnsupportedFeatureError(
            f"The {what} {quoted(text)} holds half of a UTF-16 pair, which UTF-8 "
            f"cannot store."
        ) from None
