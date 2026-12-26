"""Coercion for the public ``format=`` arguments.

Three public entry points take a format: :func:`~archivey.open_archive` and
:func:`~archivey.format_availability` take an :class:`~archivey.ArchiveFormat`, and
:func:`~archivey.open_stream` also takes a :class:`~archivey.StreamFormat` because a raw
compressed stream genuinely has no container.

Each of them accepts the format **spelled as a string** and converts it here, for the
same reason the enum arguments beside it do (see
:mod:`archivey.internal.enum_args`): the CLI and a throwaway script hold strings, and
one vocabulary shared with the CLI beats two that drift. Given something that is neither
a format nor a spelling of one, every entry point answers the same way —
:class:`~archivey.ArchiveyUsageError`, which sits outside ``ArchiveyError`` (ADR 0012)
so ``except ArchiveyError`` cannot swallow a caller bug. A string that names no format
gets the private subclass that is also a ``ValueError``; any other type gets the one
that is also a ``TypeError``.

An ``ArchiveFormat`` is a ``(container, stream)`` pair rather than an ``Enum``, so it
has no ``value`` to spell. Its two spellings are:

* the **file extension**, which is what a CLI user or a script author would type —
  ``"zip"``, ``"tar.gz"``, ``"7z"`` — read off :meth:`ArchiveFormat.file_extension` so
  a new format is spellable the day it is declared;
* the **attribute name** — ``"TAR_GZ"``, ``"SEVEN_Z"`` — read off ``_FORMAT_NAMES``, the
  same table ``repr`` and ``display_name`` use.

``DIRECTORY`` and ``UNKNOWN`` have no file extension, so only the name spells those.
Case is ignored and ``-``/``_`` are interchangeable, as everywhere else. No two formats
share an extension; ``tests/test_format_arguments.py`` fails if that stops being true.

``open_stream`` resolves a string against ``ArchiveFormat`` first and ``StreamFormat``
second. The ten spellings the two types share (``"gz"`` is both ``ArchiveFormat.GZ`` and
``StreamFormat.GZIP``) are the same format described at two levels, so the order picks a
representation rather than a meaning, and it picks the same one ``open_archive`` would.

The message is the point as much as the type is: a ``StreamFormat`` **object** handed to
an ``ArchiveFormat`` parameter is still refused rather than widened, and named alongside
the ``ArchiveFormat`` pairs that contain it, because the caller who reached there made
an understandable mistake and one message should end it.

The module also holds the tables that registration extends. A plugin format or codec
(``format_adapter.register_plugin``, ``codec_adapter.register_plugin_codec``) adds its
spellings with :func:`add_plugin_spellings`, after checking them with
:func:`plugin_spelling_clash`. A built-in sequential format
(``format_adapter.register_entry``) adds its compressed pairs' spellings the
same way (``ar.gz``). Its container is in ``SEQUENTIAL_CONTAINERS``, which
:func:`outer_stream_format` reads, and ``PAIR_SPELLED_CONTAINERS``, which
``codec_adapter`` reads so that a codec registered later spells its pair too; both
are read from core's format table, so they hold before any reader is imported.
"""

from __future__ import annotations

import functools
from collections.abc import Iterable
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, NoReturn, overload

from archivey.exceptions import (
    ArchiveyUsageError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.enum_args import normalize_spelling, spelling_table
from archivey.internal.excluded_libraries import is_stdlib
from archivey.internal.format_table import CORE_FORMATS, HandlerEntry, packaged_methods
from archivey.internal.open_names import (
    OpenName,
    _MovedConstant,
    _Named,
    core_names,
    core_spellings,
    is_core_name,
    is_plugin_name,
)
from archivey.internal.warning_site import caller_stacklevel
from archivey.types import (
    _FORMAT_NAMES,
    ArchiveFormat,
    CompressionAlgorithm,
    ContainerFormat,
    OptionalLibrary,
    StreamFormat,
)

if TYPE_CHECKING:
    from archivey.formats import FormatHandler

__all__ = ["coerce_archive_format", "coerce_stream_or_archive_format"]


# The formats core's table spells, with their names. ``tar.lz4`` stays among them
# although archivey-compressors decodes it: the constant left, the file extension did
# not change.
_SPELLED_FORMATS: dict[ArchiveFormat, str] = {
    **_FORMAT_NAMES,
    ArchiveFormat(ContainerFormat.TAR, StreamFormat("lz4")): "TAR_LZ4",
}


@functools.cache
def _archive_format_spellings() -> dict[str, ArchiveFormat]:
    """Normalized spelling -> format, for the two spellings named in the module docstring.

    Names go in first and extensions second, so an extension wins a tie. None exists
    today — the test asserts that — but the extension is the documented, CLI-facing
    spelling, so it is the one to prefer if one ever appears.
    """
    return spelling_table(
        fallback=((name, fmt) for fmt, name in _SPELLED_FORMATS.items()),
        preferred=(
            (fmt.file_extension(), fmt)
            for fmt in _SPELLED_FORMATS
            if fmt.file_extension()
        ),
    )


def _moved_constant(
    cls: type[ArchiveFormat | StreamFormat], key: str
) -> _MovedConstant | None:
    """The deprecated constant of ``cls`` whose name ``key`` spells."""
    for name, attribute in vars(cls).items():
        if isinstance(attribute, _MovedConstant) and normalize_spelling(name) == key:
            return attribute
    return None


def _moved_spelling(cls: type[ArchiveFormat | StreamFormat], key: str) -> Any:
    """What the name of a deprecated constant of ``cls`` spells (``"BROTLI"``, whose
    format is now ``"br"``), with the constant's own warning; ``None`` for another
    ``key``. It goes when the constants do."""
    constant = _moved_constant(cls, key)
    if constant is None:
        return None
    constant.warn(stacklevel=caller_stacklevel())
    return constant.value


def _moved_owner(key: str) -> ArchiveFormat | None:
    """The format that ``key`` spells as the name of a deprecated constant, without the
    warning."""
    constant = _moved_constant(ArchiveFormat, key)
    if constant is not None:
        return constant.value
    constant = _moved_constant(StreamFormat, key)
    if constant is not None:
        return ArchiveFormat(ContainerFormat.RAW_STREAM, constant.value)
    return None


# Spellings of plugin formats (``archivey.formats.register_format``), looked up after
# the built-in table, so a plugin never changes what a built-in spelling means. A
# built-in format read in one pass puts its compressed pairs here too (``ar.gz``): they
# have no named constant, so the built-in table cannot spell them.
_plugin_spellings: dict[str, ArchiveFormat] = {}

# The built-in containers whose compressed pairs are spelled as a plugin's (``ar.gz``),
# because they have no named constant: each sequential format-API container of core's
# table, read from its entry, so no reader is imported. TAR is not one: its pairs are
# named constants, and the three without one (``(TAR, LZIP)`` and the rest) are
# unspelled on purpose. ``register_codec`` spells a later codec's pair for them too.
PAIR_SPELLED_CONTAINERS: set[ContainerFormat] = {
    entry.format.container
    for entry in CORE_FORMATS
    if isinstance(entry, HandlerEntry) and entry.sequential
}

# The built-in containers read in one forward pass, so also inside any single-file
# compression stream: TAR and those above. ``cli/common.py`` keeps a copy of the rule
# that uses this, and ``tests/test_cli_outer.py`` pins the copy to it.
SEQUENTIAL_CONTAINERS: set[ContainerFormat] = {
    ContainerFormat.TAR,
    *PAIR_SPELLED_CONTAINERS,
}


def unknown_name(name: ContainerFormat | StreamFormat) -> str | None:
    """What is wrong with ``name`` when no format goes by it, or ``None``.

    Building a name checks its spelling only; the calls that use one ask this before
    they read anything.
    """
    # Before the registry is asked: a constant needs no lookup.
    if is_core_name(name):
        return None
    from archivey.internal.registry import get_registry

    registry = get_registry()
    if registry.knows_name(name) or registry.knows_unusable_name(name):
        return None
    text = str(name)
    if isinstance(name, ContainerFormat):
        stream = StreamFormat(text)
        if registry.knows_name(stream):
            raw = ArchiveFormat(ContainerFormat.RAW_STREAM, stream)
            return (
                f"{name!r}, but {text!r} is a compression, not a container: use "
                f"{raw!r} or {stream!r}."
            )
        kind, constants = "container", core_names(ContainerFormat)
    else:
        container = ContainerFormat(text)
        if registry.knows_name(container):
            return (
                f"{name!r}, but {text!r} is a container, not a compression: use "
                f"{container!r}."
            )
        kind, constants = "compression", core_names(StreamFormat)
    key = normalize_spelling(text)
    for known in (*constants, *registry.plugin_names(type(name))):
        if key in (normalize_spelling(known), normalize_spelling(known.name)):
            return f"{name!r}, which no format goes by; did you mean {known!r}?"
    return (
        f"{name!r}, which is no {kind} archivey has and none a registered plugin adds: "
        "register the plugin first, or check the spelling."
    )


def unknown_library(
    name: OptionalLibrary,
    replacements: Iterable[type[FormatHandler]] = (),
    *,
    excluded: bool,
) -> str | None:
    """What is wrong with ``name`` as a package to turn on or off, or ``None`` when
    something may decode with it: archivey, a registered plugin, or one of
    ``replacements`` (``FormatPolicy.replace``).

    A plugin may use a package it does not declare (``require_library``), so a policy
    may allow any installed one (``excluded`` false). It may not exclude one: that would
    turn nothing off for a caller who has the wrong name for what archivey uses.
    """
    if is_core_name(name):
        return None
    from archivey.internal.native_codec import module_installed
    from archivey.internal.registry import get_registry

    known = [
        *core_names(OptionalLibrary),
        *get_registry().plugin_libraries(),
        *(module for handler in replacements for module in handler.requires),
    ]
    # First: ``compression`` holds ``compression.zstd``, and is not a package itself.
    if is_stdlib(name):
        what = "archivey itself" if name == "archivey" else "a standard library module"
        return f"{name!r}, {what}, which cannot be turned off."
    if any(module == name or module.startswith(f"{name}.") for module in known):
        return None
    for module in known:
        if name.startswith(f"{module}."):
            return f"{name!r}, a module inside {module!r}: list the package."
        if module.lower() == name.lower():
            return f"{name!r}, which nothing decodes with; did you mean {module!r}?"
    package = name.partition(".")[0]
    installed = module_installed(package)
    if installed and not excluded:
        if package == name:
            return None
        return f"{name!r}, a module inside {package!r}: list the package."
    constant = core_spellings(OptionalLibrary).get(normalize_spelling(name))
    if constant is not None:
        return f"{name!r}, which nothing decodes with; did you mean {constant!r}?"
    accepted = ", ".join(repr(lib.value) for lib in core_names(OptionalLibrary))
    advice = (
        "excluding it would turn nothing off. To keep a plugin from a package it does "
        "not declare, set only_libraries= without it."
        if installed
        else "it is not installed."
    )
    return (
        f"{name!r}, a package that neither archivey nor a registered plugin declares; "
        f"{advice} archivey's own: {accepted}."
    )


def unknown_method(name: CompressionAlgorithm) -> str | None:
    """What is wrong with ``name`` as a method to turn off, or ``None``. The methods are
    archivey's and those of its packages, installed or not."""
    if is_core_name(name) or name in packaged_methods():
        return None
    for known in (*core_names(CompressionAlgorithm), *packaged_methods()):
        if known.value == normalize_spelling(name.value):
            return f"{name!r}, which nothing decodes; did you mean {known!r}?"
    return f"{name!r}, a method no decoder of archivey's or a plugin's goes by."


def checked_names(fmt: ArchiveFormat, *, call: str) -> ArchiveFormat:
    """``fmt``, once both its names are known to belong to a format."""
    for name in (fmt.container, fmt.stream):
        problem = unknown_name(name)
        if problem is not None:
            raise _UsageValueError(f"{call} got {problem}")
    return fmt


def _registered_spellings() -> dict[str, ArchiveFormat]:
    """The registered formats' spellings, once core's own formats are registered.

    A built-in sequential format adds its compressed pairs' spellings (``ar.gz``) when
    it registers, which is on the registry's first use (``registry.get_registry``),
    not on ``import archivey``.
    """
    from archivey.internal.registry import get_registry

    get_registry()
    return _plugin_spellings


def _unusable_format(value: str) -> ArchiveFormat | None:
    """The format ``value`` spells in an installed package that cannot be used, so that
    the call names what is wrong with the package."""
    from archivey.internal.autoload import why_unusable

    why = why_unusable(value)
    if why is None:
        return _unusable_pair(value)
    name = why[0]
    return (
        ArchiveFormat(name)
        if isinstance(name, ContainerFormat)
        else ArchiveFormat(ContainerFormat.RAW_STREAM, name)
    )


def _unusable_pair(value: str) -> ArchiveFormat | None:
    """The compressed pair ``value`` spells (``zoo.gz``) when one of its halves, or both,
    is a name of an installed package that cannot be used: such a package registered no
    spellings. ``None`` when no package that cannot be used is involved."""
    from archivey.internal.autoload import why_unusable
    from archivey.internal.registry import get_registry
    from archivey.internal.streams.codecs.registry import single_file_codecs

    left, dot, right = value.rpartition(".")
    if not dot:
        return None
    unusable = False
    container: ContainerFormat | StreamFormat | None = next(
        (
            base.container
            for base in get_registry().stream_pair_bases()
            if normalize_spelling(base.file_extension()) == normalize_spelling(left)
        ),
        None,
    )
    if container is None:
        why = why_unusable(left, ContainerFormat)
        if why is None:
            return None
        unusable, container = True, why[0]
    stream: ContainerFormat | StreamFormat | None = next(
        (
            codec.stream_format
            for codec in single_file_codecs()
            if codec.stream_format is not None
            and normalize_spelling(codec.stream_format) == normalize_spelling(right)
        ),
        None,
    )
    if stream is None:
        why = why_unusable(right, StreamFormat)
        if why is None:
            return None
        unusable, stream = True, why[0]
    assert isinstance(container, ContainerFormat) and isinstance(stream, StreamFormat)
    if not unusable or not pair_takes_spelling(container):
        return None
    pair = ArchiveFormat(container, stream)
    # An indexed format is never inside a compression stream, so it spells no pair.
    return pair if outer_stream_format(pair) is not None else None


def pair_takes_spelling(container: ContainerFormat) -> bool:
    """Whether a plugin codec's pair with ``container`` takes a spelling (``zoo.toy``,
    ``ar.toy``): a plugin container's does, and a built-in's only when its pairs are
    spelled that way already (``PAIR_SPELLED_CONTAINERS``), which TAR's are not."""
    return is_plugin_name(container) or container in PAIR_SPELLED_CONTAINERS


def _plugin_format_spellings(fmt: ArchiveFormat) -> tuple[str, str]:
    """The two ``format=`` spellings a registered format takes: its file extension and
    its display name."""
    return fmt.file_extension(), fmt.display_name


def plugin_spelling_clash(fmt: ArchiveFormat) -> tuple[str, ArchiveFormat] | None:
    """The first of ``fmt``'s two spellings that already names another format, and that
    format, if any.

    A spelling a built-in format or an earlier plugin holds would resolve to that
    format, so registration refuses it rather than leave ``fmt`` unspellable. The name
    of a deprecated constant (``"BROTLI"``) stays its format's: only that format takes
    it.
    """
    for spelling in _plugin_format_spellings(fmt):
        key = normalize_spelling(spelling)
        owner = _archive_format_spellings().get(key) or _registered_spellings().get(key)
        if owner is not None:
            return spelling, owner
        owner = _moved_owner(key)
        if owner is not None and owner != fmt:
            return spelling, owner
    return None


def add_plugin_spellings(fmt: ArchiveFormat) -> None:
    """Make ``fmt``'s extension and display name accepted as ``format=`` spellings."""
    assert plugin_spelling_clash(fmt) is None, "checked at registration"
    for spelling in _plugin_format_spellings(fmt):
        _plugin_spellings[normalize_spelling(spelling)] = fmt


def _accepted_archive_formats() -> str:
    """The spellings worth recommending, for a refusal message.

    Extensions only, and lowercased. ``DIRECTORY`` and ``UNKNOWN`` have no extension,
    so the check below drops them: ``open_archive`` refuses ``format="unknown"``, and
    ``format="directory"`` opens only a directory path. Lowercasing keeps the
    list from implying that case is significant, in a message whose subject is a
    spelling that ignores it. A registered plugin's extension is listed too, so a typo
    of its name is not answered with a list that leaves it out.
    """
    spellings = sorted(
        {
            fmt.file_extension().lower()
            for fmt in _SPELLED_FORMATS
            if fmt.file_extension()
        }
        | {fmt.file_extension().lower() for fmt in _registered_spellings().values()}
    )
    return ", ".join(repr(s) for s in spellings)


def outer_stream_format(fmt: ArchiveFormat) -> StreamFormat | None:
    """The codec ``open_stream`` decodes for ``fmt``, or ``None`` when it has none.

    A raw stream is its codec. A compressed tar is a tar inside a single-file
    compressed stream, and the pair's stream half is that outer codec (detection
    builds the pair from it): ``open_stream`` peels that layer only and returns the
    tar bytes, as ``gzip.open`` does for a ``.tar.gz``. The compressed pair of every
    other container read in one pass (``.a.gz``, ``.cpio.gz``, a sequential plugin's
    ``.zoo.gz``) is the same. A container no registered format goes by is taken at its
    word: only its package could say that it is read in one pass. One rule for an
    explicit ``format=``, a detected format and the accepted-spellings message, so the
    three cannot disagree. Every other container, an uncompressed tar included, has no
    compression layer to remove. ``(RAW_STREAM, UNCOMPRESSED)`` comes back as
    ``UNCOMPRESSED``, which ``open_stream`` does not decode: it refuses it at the open,
    where the message that names ``open_archive`` belongs.
    """
    if fmt.container is ContainerFormat.RAW_STREAM:
        return fmt.stream
    # First: asking about a plugin's container lists the installed packages.
    if fmt.stream is StreamFormat.UNCOMPRESSED:
        return None
    if fmt.container in SEQUENTIAL_CONTAINERS or _pairs_with_streams(fmt.container):
        return fmt.stream
    return None


def _pairs_with_streams(container: ContainerFormat) -> bool:
    """Whether ``container``, one archivey has no constant for, can be inside a
    compression stream: a registered one when its format is read in one pass, an
    unusable package's unless its manifest says it is not."""
    if not is_plugin_name(container):
        return False
    from archivey.internal.autoload import unusable_format_sequential
    from archivey.internal.registry import get_registry

    registry = get_registry()
    if registry.knows_name(container):
        return ArchiveFormat(container) in registry.stream_pair_bases()
    return unusable_format_sequential(container) is not False


def _accepted_stream_formats() -> str:
    """The spellings worth recommending for ``open_stream``, which is a narrower set.

    ``coerce_stream_or_archive_format`` resolves every archive spelling, but the
    message of ``coerce_archive_format`` would recommend ``zip``, ``tar`` and the
    other container spellings to a call that refuses them one frame later. Only the
    formats ``outer_stream_format`` gives a codec for open here.
    ``uncompressed`` coerces but is refused by ``open_stream``, which needs a
    compressed stream, so it is left out for the same reason ``DIRECTORY`` and
    ``UNKNOWN`` are left out above. The list is built from ``_SPELLED_FORMATS``, so the
    three compressed tars with no named constant — ``(TAR, LZIP)``, ``(TAR, ZLIB)``,
    ``(TAR, BROTLI)`` — are not in it: they have no spelling, and ``open_stream``
    takes them only as the ``ArchiveFormat`` object. A registered codec's spellings
    are listed too, as :func:`_accepted_archive_formats` lists a plugin's.
    """
    spellings = sorted(
        {
            fmt.file_extension().lower()
            for fmt in (*_SPELLED_FORMATS, *_registered_spellings().values())
            if outer_stream_format(fmt) is not None and fmt.file_extension()
        }
    )
    return ", ".join(repr(s) for s in spellings)


@overload
def coerce_archive_format(
    value: object, *, call: str, allow_none: Literal[False]
) -> ArchiveFormat: ...


@overload
def coerce_archive_format(
    value: object, *, call: str, allow_none: Literal[True] = True
) -> ArchiveFormat | None: ...


def coerce_archive_format(
    value: object, *, call: str, allow_none: bool = True
) -> ArchiveFormat | None:
    """Return ``value`` as an ``ArchiveFormat``, or raise ``ArchiveyUsageError``.

    ``allow_none`` covers the entry points whose ``format=`` defaults to ``None``
    (auto-detect); ``format_availability()`` has no such default and passes ``False``.
    """
    if value is None and allow_none:
        return None
    if isinstance(value, ArchiveFormat):
        return checked_names(value, call=call)
    # Before the string branch, and this ordering is the point: the open name types are
    # strings, and so are the members of several of our enums, whose value is often
    # exactly an extension spelling. Read as a string, ``ContainerFormat.TAR`` would
    # coerce to ``ArchiveFormat.TAR``: the caller's half-specified assertion silently
    # completed with an ``UNCOMPRESSED`` stream, so ``open_archive("a.tar.gz",
    # format=ContainerFormat.TAR)`` would fail as ``TruncatedError`` on a healthy
    # archive, a caller bug reported as damaged input, inside the tree
    # ``except ArchiveyError`` catches. ``coerce_enum`` orders its branches the same
    # way for the same reason.
    if isinstance(value, StreamFormat):
        # Earns its own message: it is half of the pair, so naming the pairs ends it.
        _reject_stream_format(value, call=call)
    if isinstance(value, (Enum, OpenName)):
        _reject_wrong_type(value, call=call, expected="an ArchiveFormat")
    if isinstance(value, str):
        key = normalize_spelling(value)
        fmt = _archive_format_spellings().get(key) or _registered_spellings().get(key)
        if fmt is None:
            fmt = _moved_spelling(ArchiveFormat, key) or _unusable_format(value)
        if fmt is not None:
            return fmt
    raise _usage_error_for(value)(
        f"{call} takes an ArchiveFormat (or its name as a string), but got "
        f"{_describe(value)}. Accepted: {_accepted_archive_formats()}."
    )


def coerce_stream_or_archive_format(
    value: object, *, call: str
) -> ArchiveFormat | StreamFormat | None:
    """Return ``value`` as one of the two format types, or raise ``ArchiveyUsageError``.

    ``open_stream``'s wider argument is deliberate, not an inconsistency to iron out:
    the layer it opens has no container, so the codec alone identifies it.
    """
    if value is None:
        return None
    if isinstance(value, ArchiveFormat):
        return checked_names(value, call=call)
    if isinstance(value, StreamFormat):
        problem = unknown_name(value)
        if problem is not None:
            raise _UsageValueError(f"{call} got {problem}")
        return value
    # As in ``coerce_archive_format``: a name of a third type would otherwise be read
    # as a spelling. ``ContainerFormat.ZIP`` would then coerce to
    # ``ArchiveFormat.ZIP``, refused only later by ``_resolve_stream_format``, for an
    # unrelated reason and with an unrelated message.
    if isinstance(value, (Enum, OpenName)):
        _reject_wrong_type(
            value, call=call, expected="a StreamFormat or an ArchiveFormat"
        )
    if isinstance(value, str):
        spelling = normalize_spelling(value)
        fmt = _archive_format_spellings().get(spelling)
        if fmt is not None:
            return fmt
        stream = core_spellings(StreamFormat).get(spelling)
        if stream is not None:
            return stream
        # A registered codec, or a compressed pair a sequential format reads through
        # (``ar.gz``): the same rule as the accepted list below.
        plugin = _registered_spellings().get(spelling)
        if plugin is None:
            moved = _moved_spelling(StreamFormat, spelling)
            if moved is not None:
                return moved
            plugin = _unusable_format(value)
        if plugin is not None and outer_stream_format(plugin) is not None:
            return plugin
    raise _usage_error_for(value)(
        f"{call} takes a StreamFormat or an ArchiveFormat (or either spelled as a "
        f"string), but got {_describe(value)}. "
        f"Accepted: {_accepted_stream_formats()}."
    )


def _usage_error_for(value: object) -> type[ArchiveyUsageError]:
    """A string that names no format is a bad value; anything else is the wrong type."""
    return _UsageValueError if isinstance(value, str) else _UsageTypeError


def _reject_wrong_type(value: Enum | OpenName, *, call: str, expected: str) -> NoReturn:
    """Refuse an enum member, or an open name of another type, as a *type* error.

    Reported as the wrong type rather than as an unrecognised spelling, which is what it
    is: ``ContainerFormat.TAR`` is not a misspelling of anything, it is half of the pair
    the parameter wants.
    """
    hint = ""
    if isinstance(value, ContainerFormat):
        hint = (
            " A ContainerFormat is only the container half of an ArchiveFormat's "
            "(container, stream) pair; pass the pair instead"
            + _container_pair_hint(value)
        )
    raise _UsageTypeError(f"{call} takes {expected}, but got {_describe(value)}.{hint}")


def _container_pair_hint(container: ContainerFormat) -> str:
    """Name the predefined pairs built on this container, read off ``_FORMAT_NAMES``."""
    pairs = [fmt for fmt in _FORMAT_NAMES if fmt.container is container]
    if not pairs:
        return ""
    shown = [f"ArchiveFormat.{fmt.display_name}" for fmt in pairs[:4]]
    tail = ", …" if len(pairs) > 4 else ""
    return ": " + " or ".join(shown) + tail


def _reject_stream_format(value: StreamFormat, *, call: str) -> NoReturn:
    raise _UsageTypeError(
        f"{call} takes an ArchiveFormat, but got {_describe(value)}. A StreamFormat is "
        f"only the codec half of an ArchiveFormat's (container, stream) pair"
        + _pair_hint(value)
        + "."
    )


def _describe(value: object) -> str:
    if isinstance(value, _Named):
        return repr(value)
    if isinstance(value, Enum):
        # Not repr(): `<HashAlgorithm.CRC32: 'crc32'>` buries the name typed.
        return f"{type(value).__name__}.{value.name}"
    if value is None:
        return "None"
    return f"{value!r} ({type(value).__name__})"


def _pair_hint(stream: StreamFormat) -> str:
    """Return the ``", so pass …"`` clause naming the pairs built on this codec."""
    if stream is StreamFormat.UNCOMPRESSED:
        # The "no codec" marker rather than a codec: every container-only format pairs
        # with it, so there is no short list of pairs worth naming.
        return ""

    # Read off the predefined names rather than a second table, so a new codec's pair
    # appears here the day it is declared in ``types``. Raw stream before tar: the
    # bare compressor is the likelier intent for a caller holding a StreamFormat.
    candidates = sorted(
        (
            fmt
            for fmt in _FORMAT_NAMES
            if fmt.stream is stream
            and fmt.container in (ContainerFormat.RAW_STREAM, ContainerFormat.TAR)
        ),
        key=lambda fmt: fmt.container is not ContainerFormat.RAW_STREAM,
    )
    if not candidates:
        return ""

    described = [
        f"ArchiveFormat.{fmt.display_name}"
        + (
            f" (a raw .{fmt.file_extension()} stream)"
            if fmt.container is ContainerFormat.RAW_STREAM
            else " (a tar compressed with it)"
        )
        for fmt in candidates
    ]
    return ", so pass the pair instead: " + " or ".join(described)
