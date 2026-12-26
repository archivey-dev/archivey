"""The config one opening call works with: the caller's, with the call's callback."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from archivey.config import ArchiveyConfig
    from archivey.diagnostics import OnDiagnostic


def config_with_callbacks(
    config: ArchiveyConfig,
    *,
    on_diagnostic: OnDiagnostic | None,
    inherit_from: ArchiveyConfig | None = None,
) -> ArchiveyConfig:
    """``config`` carrying the ``on_diagnostic`` one opening call reports to.

    A callback passed to the call wins over the one ``config`` already carries, which is
    there when ``config`` is a reader's own copy. A callback neither names comes from
    ``inherit_from``, the config of the reader an ``open_archive(parent=)`` call names,
    so a nested reader opened with a config of its own still reports where its parent
    does. The callback travels in a private field of the config because every reader,
    stream and collector is handed the config; the caller's object is never changed.
    """
    if on_diagnostic is None:
        on_diagnostic = config._on_diagnostic
        if on_diagnostic is None and inherit_from is not None:
            on_diagnostic = inherit_from._on_diagnostic
    if on_diagnostic is config._on_diagnostic:
        return config
    return replace(config, _on_diagnostic=on_diagnostic)
