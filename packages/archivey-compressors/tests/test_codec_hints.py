"""``codecs/codec_hints.py`` in archivey repeats what this package's handlers declare, so
that a listing needs no import of the handler. The two must agree."""

from __future__ import annotations

import pytest

from archivey import ArchiveyConfig, FormatPolicy
from archivey.formats import CodecHandler
from archivey.internal.codec_adapter import PackagedCodec
from archivey.internal.config import stream_config_from_archivey
from archivey.internal.resource_usage import handler_name
from archivey.internal.streams.codecs.codec_hints import CODEC_HINTS
from archivey.internal.streams.codecs.registry import stream_codecs

_ENTRIES = [c for c in stream_codecs() if isinstance(c, PackagedCodec) and c.hint]


def test_every_hint_is_of_a_codec_that_is_registered() -> None:
    assert {entry.codec for entry in _ENTRIES} == set(CODEC_HINTS)


@pytest.mark.parametrize("entry", _ENTRIES, ids=lambda e: str(e.name))
def test_a_hint_repeats_what_the_handler_declares(entry: PackagedCodec) -> None:
    handler = type(entry.handler)
    hint = entry.hint
    assert hint is not None
    assert issubclass(handler, CodecHandler)
    assert [(m.offset, m.magic) for m in entry.magic] == [
        (m.offset, m.data) for m in handler.magic
    ]
    assert hint.checks_content is handler.checks_content
    assert hint.checks_frames is (handler.frame_check is not None)
    assert (hint.requirement is None) == (not handler.requires)
    assert (hint.install_both is None) == (hint.requirement is None)
    if hint.requirement is not None:
        assert hint.requirement.install_hint == handler.install_hint


@pytest.mark.parametrize("entry", _ENTRIES, ids=lambda e: str(e.name))
def test_a_decode_lists_the_handler_and_its_library(entry: PackagedCodec) -> None:
    """``backends_used`` names the package's code for every codec, with or without a
    library, and the library by archivey's name for it."""
    # Without archivey-speedups, which decodes Brotli in place of its library.
    formats = FormatPolicy(exclude_libraries={"archivey-speedups"})
    config = stream_config_from_archivey(
        ArchiveyConfig(formats=formats), streaming=False
    )
    codec, *libraries = entry.backend_uses(config)
    assert codec == ("codec", handler_name(entry.handler))
    assert codec[1].startswith("archivey_compressors.")
    requirement = entry.requirement
    expected = [] if requirement is None else [("library", str(requirement.name))]
    assert libraries == expected
