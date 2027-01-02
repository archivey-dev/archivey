"""One table: the same format names through every public call that takes one.

A name gets its meaning from the registry, and each call has to ask it. A call that
decides by itself goes wrong at the edges: a format whose package is missing, or one
only its package can read. So each kind of name is set up once here and put through all
the
calls, which must agree."""

from __future__ import annotations

import io
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ArchiveyError,
    ArchiveyUsageError,
    ContainerFormat,
    FormatPolicy,
    PackageNotInstalledError,
    StreamFormat,
    detect_format,
    format_availability,
    open_archive,
    open_stream,
)
from archivey.formats import register_codec, register_format
from archivey.internal import autoload, discovery
from archivey.internal.format_table import HandlerEntry
from archivey.internal.plugin_registration import register_hint, registration_scope
from archivey.internal.registry import get_registry
from archivey.types import FormatSupport
from tests.plugin_packages import ACE_MAGIC, ACE_MANIFEST, ace_package, install
from tests.test_codec_api import ToyHandler
from tests.test_format_api_sequential import ToysHandler

READ = "read"
"""The name is a format's, and archivey can read it."""
UNREADABLE = "unreadable"
"""The name is a format's, and its package is missing or cannot be used."""
UNKNOWN = "unknown"
"""No format goes by the name."""

_ACE = ArchiveFormat("ace")
_HINT = HandlerEntry(
    "archivey-ace", _ACE, extensions=(".ace",), magic=((0, ACE_MAGIC),)
)
_NEEDS_A_LATER_API = ACE_MANIFEST.replace('api = "1.0"', 'api = "99.0"')
assert _NEEDS_A_LATER_API != ACE_MANIFEST


def _nothing(site: Path) -> None:
    pass


def _registered(site: Path) -> None:
    register_format(ToysHandler)


def _codec(site: Path) -> None:
    register_codec(ToyHandler)


def _known_to_archivey(site: Path) -> None:
    register_hint(get_registry(), _HINT)


def _installed(site: Path, manifest: str = ACE_MANIFEST) -> None:
    install(site, "archivey-ace", ace_package(manifest), points="ace = ace_plugin")
    autoload.register_installed(get_registry())


def _installed_and_known(site: Path) -> None:
    _known_to_archivey(site)
    _installed(site)


def _installed_and_unusable(site: Path) -> None:
    _installed(site, _NEEDS_A_LATER_API)


def _known_and_unusable(site: Path) -> None:
    _known_to_archivey(site)
    _installed_and_unusable(site)


_CONTAINERS = [
    pytest.param(_nothing, "zip", READ, id="archivey's own"),
    pytest.param(_registered, "toys", READ, id="registered in code"),
    pytest.param(_installed, "ace", READ, id="installed package"),
    pytest.param(_installed_and_known, "ace", READ, id="known, installed"),
    pytest.param(_known_to_archivey, "ace", UNREADABLE, id="known, not installed"),
    pytest.param(_installed_and_unusable, "ace", UNREADABLE, id="unusable package"),
    pytest.param(_known_and_unusable, "ace", UNREADABLE, id="known, unusable"),
    pytest.param(_nothing, "ace", UNKNOWN, id="nothing's"),
]
_STREAMS = [
    pytest.param(_nothing, "gz", READ, id="archivey's own"),
    pytest.param(_codec, "toy", READ, id="registered in code"),
    pytest.param(_nothing, "toy", UNKNOWN, id="nothing's"),
]


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A directory on ``sys.path`` to install in, and no plugin registered yet."""
    path = tmp_path / "site"
    path.mkdir()
    monkeypatch.syspath_prepend(str(path))
    monkeypatch.delenv(autoload.SWITCH, raising=False)
    before = set(sys.modules)
    discovery._exposing.cache_clear()
    with registration_scope():
        autoload._state.packages.clear()
        yield path
    discovery._exposing.cache_clear()
    for name in set(sys.modules) - before:
        if name.startswith("ace_"):
            del sys.modules[name]


def _junk() -> io.BytesIO:
    return io.BytesIO(b"no format's bytes, but long enough to read a header from")


def _config(name: ContainerFormat | StreamFormat, param: str) -> ArchiveyConfig:
    names = {name}
    policy = (
        FormatPolicy(only=names) if param == "only" else FormatPolicy(exclude=names)
    )
    return ArchiveyConfig(formats=policy)


def _outcome(call: Callable[[], object]) -> str:
    """What the call says of the name. An error about the junk it reads comes after the
    name was accepted."""
    try:
        call()
    except PackageNotInstalledError:
        return UNREADABLE
    except ArchiveyUsageError:
        return UNKNOWN
    except ArchiveyError:
        pass
    return READ


def _in_a_policy(
    name: ContainerFormat | StreamFormat,
) -> dict[str, Callable[[], object]]:
    """The calls that take a policy. Naming a format there does not read it, so one
    whose package is missing is as good as any other."""
    calls: dict[str, Callable[[], object]] = {}
    for param in ("only", "exclude"):
        config = _config(name, param)
        calls |= {
            f"open_archive {param}": lambda c=config: open_archive(_junk(), config=c),
            f"open_stream {param}": lambda c=config: open_stream(_junk(), config=c),
            f"detect_format {param}": lambda c=config: detect_format(_junk(), config=c),
            f"format_availability {param}": lambda c=config: format_availability(
                "zip", config=c
            ),
            f"allows {param}": lambda c=config: c.formats.allows(ArchiveFormat.ZIP),
        }
    return calls


@pytest.mark.parametrize(("setup", "name", "expected"), _CONTAINERS)
def test_every_call_agrees_about_a_container(
    site: Path, setup: Callable[[Path], None], name: str, expected: str
) -> None:
    setup(site)
    fmt = ArchiveFormat(name)
    opening = {
        "open_archive, a string": lambda: open_archive(_junk(), format=name),
        "open_archive, a format": lambda: open_archive(_junk(), format=fmt),
    }
    assert {how: _outcome(call) for how, call in opening.items()} == dict.fromkeys(
        opening, expected
    )
    asking = _in_a_policy(fmt.container) | {
        "format_availability, a string": lambda: format_availability(name),
        "format_availability, a format": lambda: format_availability(fmt),
        "allows it": lambda: FormatPolicy().allows(fmt),
    }
    known = UNKNOWN if expected == UNKNOWN else READ
    assert {how: _outcome(call) for how, call in asking.items()} == dict.fromkeys(
        asking, known
    )
    if expected != UNKNOWN:
        # Not ``missing``, which may name an optional codec of ZIP's.
        support = format_availability(fmt).support
        assert (support is FormatSupport.NONE) == (expected == UNREADABLE)


@pytest.mark.parametrize(("setup", "name", "expected"), _STREAMS)
def test_every_call_agrees_about_a_stream(
    site: Path, setup: Callable[[Path], None], name: str, expected: str
) -> None:
    setup(site)
    stream = StreamFormat(name)
    pair = ArchiveFormat(ContainerFormat.RAW_STREAM, stream)
    calls = _in_a_policy(stream) | {
        "open_stream, a string": lambda: open_stream(_junk(), format=name),
        "open_stream, a stream": lambda: open_stream(_junk(), format=stream),
        "open_stream, a pair": lambda: open_stream(_junk(), format=pair),
        "open_archive, a string": lambda: open_archive(_junk(), format=name),
        "open_archive, a pair": lambda: open_archive(_junk(), format=pair),
        "format_availability, a string": lambda: format_availability(name),
        "format_availability, a pair": lambda: format_availability(pair),
        "allows it": lambda: FormatPolicy().allows(pair),
        "allows it around a TAR": lambda: FormatPolicy().allows(
            ArchiveFormat(ContainerFormat.TAR, stream)
        ),
    }
    assert {how: _outcome(call) for how, call in calls.items()} == dict.fromkeys(
        calls, expected
    )
