"""Core's format table repeats, as data, what each handler declares (plugin-platform
step 1.1): the registry is to read the entries without importing the reader modules,
so an entry that drifts from its handler would detect a format the reader does not
match. This test holds every entry to its handler."""

from __future__ import annotations

import pytest

from archivey.formats import FormatHandler, SequentialFormatHandler
from archivey.internal.format_table import (
    CORE_FORMATS,
    HandlerEntry,
    handler_entry,
    load,
)
from archivey.types import ArchiveFormat

_ENTRIES = [e for e in CORE_FORMATS if isinstance(e, HandlerEntry)]


@pytest.mark.parametrize("entry", _ENTRIES, ids=lambda e: e.handler.rpartition(":")[2])
def test_an_entry_says_what_its_handler_declares(entry: HandlerEntry) -> None:
    handler = load(entry.handler)
    assert isinstance(handler, type) and issubclass(handler, FormatHandler)
    assert entry.format == handler.format
    assert entry.extensions == tuple(handler.extensions)
    assert entry.magic == tuple((m.offset, m.data) for m in handler.magic)
    probe = None if entry.probe is None else load(entry.probe)
    assert probe is handler.probe
    assert entry.supports_password is handler.supports_password
    assert entry.requires == tuple(handler.requires)
    assert entry.install_hint == handler.install_hint
    assert entry.sequential is issubclass(handler, SequentialFormatHandler)
    assert entry.uses_encoding is bool(handler.uses_encoding)
    reason = getattr(handler, "non_seekable_reason", None)
    assert entry.non_seekable_reason == (None if entry.sequential else reason)


def test_each_format_has_one_entry() -> None:
    formats = [e.format for e in _ENTRIES]
    assert len(formats) == len(set(formats))
    for entry in _ENTRIES:
        assert handler_entry(entry.format) is entry
    assert handler_entry(ArchiveFormat.ZIP) is None


def test_a_named_check_is_importable() -> None:
    for entry in _ENTRIES:
        refinement_checks = tuple(check for _, check in entry.refines)
        for path in (
            entry.before_open,
            entry.stub_validator,
            entry.probe,
            *refinement_checks,
        ):
            if path is not None:
                assert callable(load(path))


def test_a_lazy_check_names_the_function_it_stands_for() -> None:
    from archivey.internal.format_adapter import _lazy

    path = "archivey.internal.backends.cpio_reader:_binary_probe"
    wrapper = _lazy(path)
    assert path in repr(wrapper)
