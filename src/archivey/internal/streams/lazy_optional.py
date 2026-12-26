"""An optional package, looked up without importing it and imported on first use.

Shared by ``codecs`` (``codecs/deps.py`` holds the codecs' packages) and
:mod:`~archivey.internal.streams.crypto`, so it sits below both.
"""

from __future__ import annotations

import importlib
import importlib.util
from types import ModuleType

from archivey.internal import logs
from archivey.types import OptionalLibrary


def warn_import_failed(name: str, exc: Exception) -> None:
    """Log that a package is installed and does not import (a broken wheel, a missing
    shared library). The caller then treats it as absent."""
    logs.streams.warning(
        "%r is installed but failed to import (%r); archivey reads as "
        "if it were absent.",
        str(name),
        exc,
    )


class LazyOptional:
    """An optional package that is found without importing it, and imported on first use.

    On a free-threaded CPython, importing an extension module that has not declared
    free-thread support re-enables the GIL for the whole process. pyppmd, inflate64,
    brotli and rapidgzip are such modules (measured 2026-10-08 on 3.13t, 3.14t and
    3.15t). Importing them when this module loads would re-enable the GIL for every
    program that imports archivey with them installed, even one that never opens a
    stream they decode. So :meth:`available` only looks the package up, and the import
    waits for :meth:`load`, which a codec calls when it opens a stream that needs it.
    zstd, lz4 and compress-utils keep the GIL disabled. They are lazy so that a program
    that never needs them skips them, and so that a package a policy turns off is not
    imported.

    There is no lock: two threads in :meth:`load` at once both get the same module
    (the import system serialises the import), and every field write stores the value
    the other thread would store, so a lost update changes nothing. A new field that is
    not repeat-safe in that way needs a lock.
    """

    def __init__(
        self,
        name: OptionalLibrary,
        *,
        module: str | None = None,
        present: bool | None = None,
    ) -> None:
        self.name = name
        # The module :meth:`load` imports: ``name``'s own, or one inside it.
        self._import_name = module or str(name)
        # ``present=`` overrides the lookup: ``False`` stands for an absent package
        # (also one archivey does not use here), ``True`` for an installed one (tests).
        self._present = present
        self._module: ModuleType | None = None
        self._import_failed = False
        # A decoder child could not import it (``failed_in_child``).
        self.child_import_failed = False

    def available(self) -> bool:
        """Whether the package is installed. Does not import it."""
        if self._present is None:
            try:
                self._present = importlib.util.find_spec(self.name) is not None
            except (ImportError, ValueError):
                self._present = False
        return self._present

    def load(self) -> ModuleType | None:
        """The imported package, or ``None`` if it is absent or fails to import.

        A package that is found but fails to import (a broken wheel, a missing shared
        library) is logged once and then treated as absent, as it was when these were
        imported with this module. Any exception counts: the import runs inside a codec
        open, where an untranslated error from another package would be a surprise.
        """
        if self._module is None and not self._import_failed and self.available():
            try:
                self._module = importlib.import_module(self._import_name)
            except Exception as exc:  # noqa: BLE001 - any import failure means absent
                self._import_failed = True
                warn_import_failed(self.name, exc)
        return self._module

    def failed_in_child(self, exc: BaseException) -> None:
        """Record that a decoder child process could not import the package, and log
        it once. Only decoders that run in a child read :attr:`child_import_failed`:
        a child is a fresh interpreter, so this process may still import it."""
        if not self.child_import_failed:
            self.child_import_failed = True
            logs.streams.warning(
                "%r cannot be imported in a decoder process (%r); archivey decodes "
                "there as if it were absent.",
                str(self.name),
                exc,
            )

    def loaded(self) -> ModuleType | None:
        """The package if it has been imported already, else ``None``. Never imports.

        For exception translation: an exception from a package that was never
        imported cannot be one of that package's own types.
        """
        return self._module
