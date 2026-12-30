"""``ArchiveyConfig.UNTRUSTED``: the settings for files you did not make, ready-made.

The upload recipes build these by hand; the preset holds them in one place, and the
recipes start from it. The maintainer chose on 2026-11-27 that the 0.6.0 API trims,
this preset among them, go into 0.6.0.
"""

from __future__ import annotations

import copy
import dataclasses
import io
import pickle
import sys
import warnings
import zipfile
from collections.abc import Callable

import pytest

import archivey
from archivey import ArchiveyConfig, DiagnosticPolicy, FormatPolicy
from archivey.config import AcceleratorMode, ProcessIsolation


def test_the_preset_holds_the_upload_settings() -> None:
    config = ArchiveyConfig.UNTRUSTED
    assert config.formats == FormatPolicy.COMMON
    assert config.diagnostic_policy == DiagnosticPolicy.STRICT
    assert config.process_isolation is ProcessIsolation.NATIVE_DECODERS
    assert config.listing_limits.max_members == 10_000
    assert config.listing_limits.max_metadata_bytes == 4 * 2**20
    assert config.decoder_limits.max_decoder_memory == 256 * 2**20
    assert config.decoder_limits.max_key_derivation_rounds == 2**24
    assert config.extraction_limits.max_extracted_bytes == 500 * 2**20
    assert config.extraction_limits.max_entries == 10_000
    assert config.use_rapidgzip is AcceleratorMode.OFF


def test_everything_else_is_the_default() -> None:
    changed = {
        "formats",
        "diagnostic_policy",
        "process_isolation",
        "listing_limits",
        "decoder_limits",
        "extraction_limits",
        "use_rapidgzip",
        "_isolation_warned",  # Private: marks the preset, sets nothing.
    }
    default = ArchiveyConfig()
    for f in dataclasses.fields(ArchiveyConfig):
        if f.name not in changed:
            assert getattr(ArchiveyConfig.UNTRUSTED, f.name) == getattr(
                default, f.name
            ), f.name
    for name in ("listing_limits", "decoder_limits", "extraction_limits"):
        group = getattr(ArchiveyConfig.UNTRUSTED, name)
        base = type(group)()
        moved = {
            g.name
            for g in dataclasses.fields(group)
            if getattr(group, g.name) != getattr(base, g.name)
        }
        assert moved <= {
            "max_members",
            "max_metadata_bytes",
            "max_decoder_memory",
            "max_key_derivation_rounds",
            "max_extracted_bytes",
            "max_entries",
        }, (name, moved)


def test_a_caller_adjusts_it_with_replace_without_a_warning() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        config = dataclasses.replace(ArchiveyConfig.UNTRUSTED, read_link_targets=False)
    assert config.formats == FormatPolicy.COMMON
    assert config.read_link_targets is False


def _build(value: ProcessIsolation | str) -> ArchiveyConfig:
    return ArchiveyConfig(process_isolation=value)  # type: ignore[arg-type]


def _replace(value: ProcessIsolation | str) -> ArchiveyConfig:
    return dataclasses.replace(ArchiveyConfig(), process_isolation=value)  # type: ignore[arg-type]


def _copy_replace(value: ProcessIsolation | str) -> ArchiveyConfig:
    if sys.version_info < (3, 13):
        pytest.skip("copy.replace needs Python 3.13")
    return copy.replace(ArchiveyConfig(), process_isolation=value)  # type: ignore[arg-type]


@pytest.mark.parametrize("make", [_build, _replace, _copy_replace])
@pytest.mark.parametrize("value", [ProcessIsolation.NATIVE_DECODERS, "native_decoders"])
def test_choosing_native_decoders_warns_at_the_callers_line(
    make: Callable[[ProcessIsolation | str], ArchiveyConfig],
    value: ProcessIsolation | str,
) -> None:
    with pytest.warns(DeprecationWarning, match="KNOWN_CRASHES.*0.9.0") as caught:
        config = make(value)
    assert config.process_isolation is ProcessIsolation.NATIVE_DECODERS
    assert [w.filename for w in caught] == [__file__]
    assert [w.lineno for w in caught] == [
        make.__code__.co_firstlineno + 1 + (2 if make is _copy_replace else 0)
    ]


def test_only_the_choice_of_native_decoders_warns() -> None:
    """Neither the preset, nor a copy, nor archivey's own copy for a call warns."""
    with pytest.warns(DeprecationWarning):
        chosen = _build(ProcessIsolation.NATIVE_DECODERS)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as zf:
        zf.writestr("a.txt", "hello")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for value in (ProcessIsolation.KNOWN_CRASHES, ProcessIsolation.NONE):
            _build(value)
        for config in (chosen, ArchiveyConfig.UNTRUSTED):
            dataclasses.replace(config, read_link_targets=False)
            assert pickle.loads(pickle.dumps(config)) == config
            data.seek(0)
            with archivey.open_archive(
                data, config=config, on_diagnostic=lambda _: None
            ) as archive:
                assert archive.read("a.txt") == b"hello"


def test_a_config_that_left_native_decoders_warns_when_it_returns() -> None:
    left = dataclasses.replace(
        ArchiveyConfig.UNTRUSTED, process_isolation=ProcessIsolation.KNOWN_CRASHES
    )
    with pytest.warns(DeprecationWarning, match="NATIVE_DECODERS"):
        dataclasses.replace(left, process_isolation=ProcessIsolation.NATIVE_DECODERS)


def test_the_warned_marker_does_not_affect_equality() -> None:
    config = _build(ProcessIsolation.NATIVE_DECODERS)
    unmarked = dataclasses.replace(ArchiveyConfig.UNTRUSTED)
    object.__setattr__(unmarked, "_isolation_warned", False)
    assert unmarked == ArchiveyConfig.UNTRUSTED
    assert "_isolation_warned" not in repr(config)


def test_it_is_not_a_root_name() -> None:
    assert "UNTRUSTED" not in archivey.__all__
