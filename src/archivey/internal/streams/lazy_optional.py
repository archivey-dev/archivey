"""An optional package, looked up without importing it and imported on first use.

Shared by ``codecs`` (``codecs/deps.py`` holds the codecs' packages) and
:mod:`~archivey.internal.streams.crypto`, so it sits below both.
"""

from __future__ import annotations

import importlib
import importlib.util
import re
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
        minimum: tuple[int, ...] | None = None,
        distribution: str | None = None,
        why_minimum: str = "",
    ) -> None:
        self.name = name
        # The module :meth:`load` imports: ``name``'s own, or one inside it.
        self._import_name = module or str(name)
        # ``present=`` overrides the lookup: ``False`` stands for an absent package
        # (also one archivey does not use here), ``True`` for an installed one (tests).
        self._present = present
        # The oldest release to use. An older one reads as absent (:meth:`too_old`).
        self._minimum = minimum
        # Its name on PyPI, where that is not its import name; and what an older
        # release does wrong, for :meth:`too_old_reason`.
        self._distribution = distribution or str(name)
        self._why_minimum = why_minimum
        self._too_old: str | None = None
        self._module: ModuleType | None = None
        self._import_failed = False

    def available(self) -> bool:
        """Whether the package is installed. Does not import it."""
        if self._present is None:
            try:
                found = importlib.util.find_spec(self.name) is not None
            except (ImportError, ValueError):
                found = False
            self._present = found and not self.too_old()
        return self._present

    def too_old(self) -> str:
        """The installed version when it is older than ``minimum``, else ``""``. Does
        not import the package. A prerelease of ``minimum`` (``1.3.3rc1``) is older
        than it. A version that cannot be found or read does not count as old: a frozen
        application carries the package without its metadata."""
        if self._too_old is None:
            old = ""
            if self._minimum is not None:
                from importlib.metadata import PackageNotFoundError, distribution

                try:
                    # Not ``version()``, which warns or raises ``KeyError``, by Python
                    # version, for metadata that names no version.
                    metadata = distribution(self._distribution).metadata
                    (installed, *_) = metadata.get_all("Version") or ("",)
                except PackageNotFoundError:
                    installed = ""
                release = re.match(
                    r"([0-9]+(?:\.[0-9]+)*)([-_.]?(?:a|b|c|rc|pre|dev))?",
                    installed.lower(),
                )
                if release is not None:
                    numbers = tuple(map(int, release[1].split(".")))
                    if numbers < self._minimum or (
                        numbers == self._minimum and release[2]
                    ):
                        old = installed
            self._too_old = old
        return self._too_old

    def too_old_reason(self) -> str:
        """Why the installed version is not used and how to upgrade it, or ``""`` when
        it is not too old: "install it" is not the fix then."""
        old = self.too_old()
        if not old:
            return ""
        assert self._minimum is not None
        name, minimum = self._distribution, ".".join(map(str, self._minimum))
        return (
            f"archivey needs {name} {minimum} or newer, and {name} {old}, which "
            f"{self._why_minimum}, is installed: run pip install '{name}>={minimum}'"
        )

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

    def loaded(self) -> ModuleType | None:
        """The package if it has been imported already, else ``None``. Never imports.

        For exception translation: an exception from a package that was never
        imported cannot be one of that package's own types.
        """
        return self._module
