"""Archivey — Python library for reading, streaming, and safely extracting archives.

The public API has two tiers. The names most callers need are importable from
``archivey`` itself and listed in ``__all__``: the entry functions, the reader, member,
format and report types, the configuration and policy types, and the errors callers
catch most. Every other public name is imported from the submodule that defines it:

- :mod:`archivey.core` — ``open_archive`` / ``open_stream`` / detection and the format
  registry queries
- :mod:`archivey.reader` — ``ArchiveReader`` / ``ForwardArchiveReader`` ABCs and the
  member selection types
- :mod:`archivey.types` — formats, members, compression, extraction policies/results,
  format availability
- :mod:`archivey.detection` — ``FormatInfo`` / ``DetectionConfidence``
- :mod:`archivey.config` — ``ArchiveyConfig``, limits, passwords, accelerators
- :mod:`archivey.cost` — listing/access cost receipt
- :mod:`archivey.diagnostics` — advisory codes, summaries, extraction reports
- :mod:`archivey.exceptions` — the whole error hierarchy
- :mod:`archivey.format_policy` — ``FormatPolicy``, which formats one open may use
- :mod:`archivey.detection_cost` — detection budgets and receipts
- :mod:`archivey.terminal` — terminal-safe display helpers
- :mod:`archivey.paths` — destination naming, member globs and ``sanitize_names``
- :mod:`archivey.formats` — the experimental interface for adding formats

Each submodule's ``__all__`` lists its public names, with the same compatibility promise
as the root's. The root exposes no other public name apart from submodules.
"""

# Declared here so type checkers see a ``str``; the value comes from the module
# ``__getattr__`` at the end of this file, on first access.
__version__: str

from archivey.config import ArchiveyConfig
from archivey.core import (
    detect_format,
    format_availability,
    open_archive,
    open_pipe,
    open_stream,
)
from archivey.diagnostics import (
    Diagnostic,
    DiagnosticCode,
    DiagnosticPolicy,
    ExtractionReport,
)
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    EncryptionError,
    FormatDetectionError,
    PackageNotInstalledError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.format_policy import FormatPolicy
from archivey.reader import ArchiveReader, ArchiveStream, ForwardArchiveReader
from archivey.types import (
    ArchiveFormat,
    ArchiveInfo,
    ArchiveMember,
    ContainerFormat,
    ExtractionPolicy,
    MemberType,
    OnProblem,
    StreamFormat,
)

__all__ = [
    "ArchiveFormat",
    "ArchiveInfo",
    "ArchiveMember",
    "ArchiveReader",
    "ArchiveStream",
    "ArchiveyConfig",
    "ArchiveyError",
    "ArchiveyUsageError",
    "ContainerFormat",
    "CorruptionError",
    "Diagnostic",
    "DiagnosticCode",
    "DiagnosticPolicy",
    "EncryptionError",
    "ExtractionPolicy",
    "ExtractionReport",
    "FormatDetectionError",
    "FormatPolicy",
    "ForwardArchiveReader",
    "MemberType",
    "OnProblem",
    "PackageNotInstalledError",
    "ResourceLimitError",
    "StreamFormat",
    "TruncatedError",
    "UnsupportedFeatureError",
    "__version__",
    "detect_format",
    "format_availability",
    "open_archive",
    "open_pipe",
    "open_stream",
]


def _pin_public_module() -> None:
    """Report a public module as the module of every public function defined under ``internal``.

    Public classes are defined in public modules (:mod:`archivey.reader`,
    :mod:`archivey.types`, :mod:`archivey.detection`, …), so their ``__module__`` is
    already a stable path and this leaves them alone. Some public functions are still
    defined under ``archivey.internal``: ``detect_format``, the three registry queries,
    ``sanitize_names`` and plugin helpers of ``archivey.formats`` such as
    ``collision_key``. ``pickle`` records a function's ``__module__``, so a persisted
    reference to one would otherwise name an internal path that could then never move
    without breaking the caller's data. Pinned here, it names the public module that
    exports it, the root first, and ``repr()``, ``help()`` and ``inspect.getmodule``
    say the same. That path moves only with the public spelling, under the deprecation
    rule. The internal layout stays free to change; ``internal`` imports still see the same objects.

    Computed over the ``__all__`` of the root, ``archivey.core``, ``archivey.paths`` and
    ``archivey.formats``, the modules that export functions defined under ``internal``,
    rather than listed, so a function added to one of them later is covered too; for
    any other public module, ``tests/test_public_api.py`` fails on such a function.
    Classes are not pinned: a class's string annotations and ``inspect.getsource``
    both go through its ``__module__``, and a pin would send them to the wrong
    namespace. A public class belongs in a public module, and
    ``tests/test_public_api.py`` fails on one defined under ``internal``, except the
    diagnostic contexts, which pickle by ``kind``.
    """
    import sys
    from types import FunctionType

    import archivey.core
    import archivey.formats
    import archivey.paths

    modules = (sys.modules[__name__], archivey.core, archivey.paths, archivey.formats)
    for module in modules:
        for name in module.__all__:
            if name == "__version__":
                continue  # a str, and not bound until first access (``__getattr__``)
            obj = vars(module)[name]
            if isinstance(obj, FunctionType) and obj.__module__.startswith(
                "archivey.internal"
            ):
                obj.__module__ = module.__name__


_pin_public_module()
del _pin_public_module


def _bind_annotation_names() -> None:
    """Give the modules that import a public annotation's type only for type checking
    that type at runtime, so ``typing.get_type_hints`` resolves every public signature.

    These modules import each other, so the names cannot be imported at the top of the
    module: ``types`` and ``diagnostics`` raise ``exceptions``' errors, and
    ``exceptions`` names their classes in its constructors; ``diagnostics`` builds on
    ``types``' classes, and ``ArchiveMember.diagnostics`` returns ``Diagnostic``. This
    is the one place such names are bound, once every module has loaded; a module with
    no cycle imports its annotation types directly. ``tests/test_public_annotations.py``
    fails when a new public annotation needs one.
    """
    import archivey.exceptions as exceptions_module
    import archivey.types as types_module
    from archivey.detection_cost import TierSkip
    from archivey.diagnostics import Diagnostic, ExtractionReport
    from archivey.types import ArchiveFormat, MemberType, MissingComponent

    bindings = {
        exceptions_module: (
            Diagnostic,
            ExtractionReport,
            ArchiveFormat,
            MemberType,
            MissingComponent,
            TierSkip,
        ),
        types_module: (Diagnostic,),
    }
    for module, names in bindings.items():
        for obj in names:
            vars(module).setdefault(obj.__name__, obj)


_bind_annotation_names()
del _bind_annotation_names


def __getattr__(name: str) -> object:
    """Compute ``__version__`` on first access (PEP 562).

    ``importlib.metadata`` is a measurable part of ``import archivey`` on a core-only
    install, for a string most callers never read. (Some optional codec packages import
    it for their own version, so with those installed the saving is smaller.) The
    version is cached in the module globals, so this runs once; the import stays inside
    the function so nothing from it reaches the public namespace.
    """
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version

        try:
            value = version("archivey")
        except PackageNotFoundError:
            value = "0.0.0+unknown"
        globals()["__version__"] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
