"""Core's table entries for codecs written on the public interface
(``core_handler.CoreHandlerCodec``) restate what their handler declares, so that
detection and listing need no import of the handler. Core reads the entry's copies
(the stream rules, the verification level), so the two must agree: a test per codec
covered only ``.Z`` and pbzx."""

from __future__ import annotations

import pytest

from archivey.formats import CodecHandler
from archivey.internal.streams.codecs.core_handler import CoreHandlerCodec
from archivey.internal.streams.codecs.registry import stream_codecs

_ENTRIES = [c for c in stream_codecs() if isinstance(c, CoreHandlerCodec)]


def test_core_has_handler_entries() -> None:
    assert len(_ENTRIES) >= 3


@pytest.mark.parametrize("entry", _ENTRIES, ids=lambda e: e.handler_path)
def test_the_core_entry_declares_what_its_handler_does(entry: CoreHandlerCodec) -> None:
    handler = type(entry.handler)
    assert issubclass(handler, CodecHandler)
    assert [(m.offset, m.magic) for m in entry.magic] == [
        (m.offset, m.data) for m in handler.magic
    ]
    assert entry.concatenated is handler.concatenated
    assert entry.restart_points is handler.restart_points
    assert entry.holds_back_errors is handler.holds_back_errors
    assert entry.checks_content is handler.checks_content
    assert entry.checks_frames is (handler.frame_check is not None)
