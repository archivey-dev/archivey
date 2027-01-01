"""Archivey — Python library for reading, streaming, and safely extracting archives.

**The main calls:**

    import archivey

    # Open any supported format. The format comes from the file's contents.
    with archivey.open_archive("photos.zip") as archive:
        for member in archive:                      # ArchiveMember objects
            print(member.name, member.size, member.is_file)
        data = archive.read("notes.txt")            # the whole file, as bytes
        with archive.open("video.mp4") as stream:   # a file object, for a large one
            start = stream.read(1024)

    # Read every member in one pass: the fast way for .tar.xz, .7z and .rar.
    with archivey.open_archive("backup.tar.gz") as archive:
        for member, stream in archive.stream_members():
            if stream is not None:                  # None for a member with no data
                size = len(stream.read())

    # Extract safely. The names in the archive cannot write outside "out".
    with archivey.open_archive("download.zip") as archive:
        archive.extract_all("out")

    # Check every member. The report lists the ones that failed and signs of damage.
    # Some damage keeps the archive from opening at all: open_archive() raises then.
    with archivey.open_archive("backup.tar.gz") as archive:
        report = archive.verify_all()
        if not report.ok:
            print(report)

    # Decompress a single file.
    with archivey.open_stream("notes.txt.gz") as stream:
        data = stream.read()

**Easy to get wrong:**

- Read a stream from ``stream_members()`` inside the loop, before it moves on. While the
  loop runs, ``archive.open()`` and ``archive.read()`` raise.
- Extract with ``extract_all()``. Do not build a path from ``member.name``: it can be
  absolute or contain ``..``.
- ``extract_all()`` writes every member it can, then raises the first problem's error,
  whose ``report`` attribute has a result per member. What it wrote stays on disk.
  ``on_problem="continue"`` returns the report instead: test ``report.ok``.
- ``ArchiveyError`` covers problems with the archive. A missing name raises
  ``KeyError``, a missing file ``FileNotFoundError``, and a mistake in the calling code
  ``ArchiveyUsageError``, which is not an ``ArchiveyError``.
- ``read()`` loads the whole member into memory. For an archive you do not trust, pass
  ``max_bytes=``: a larger member raises ``ResourceLimitError``.
- Pass ``password=`` to ``open_archive()`` for an encrypted archive.
- ``open_pipe(source)`` opens a binary file object that cannot seek, such as a pipe or a
  socket's ``makefile("rb")``. The archive can then be read once, from start to end.
  A format that has to seek, such as 7z, also needs ``allow_temp_copy=True``.
  Test that code on a ZIP: ``member.type``, ``is_file`` and others raise inside the
  loop, because a ZIP records them at its end.
- ``verify_all()`` raises ``DiagnosticRaisedError`` for a problem that the config's
  ``diagnostic_policy`` raises on. By default it raises on none.

The documentation is at https://archivey-dev.github.io/archivey/.

**Where the names are.** The public API has two tiers. The names most callers need are
importable from ``archivey`` itself and listed in ``__all__``: the entry functions, the
reader, member, format and report types, the configuration and policy types, and the
errors callers catch most. Every other public name is imported from the submodule that
defines it:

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
- :mod:`archivey.writing` — the experimental functions that write archives
- :mod:`archivey.hashing` — ``git_tree_hash``, the experimental hash of a whole archive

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
    """Compute ``__version__`` on first access (PEP 562), and say where an exception
    that is not at the root lives.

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
    message = f"module {__name__!r} has no attribute {name!r}"
    # Only the exceptions most code catches are at the root. Code that guesses that the
    # rest are too usually does so in an ``except`` clause, which runs for the first
    # time when something already failed.
    from archivey import exceptions

    found = getattr(exceptions, name, None)
    if (
        name in exceptions.__all__
        and isinstance(found, type)
        and issubclass(found, Exception)
    ):
        message += f"; it is archivey.exceptions.{name}"
    raise AttributeError(message)
