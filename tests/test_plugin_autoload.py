"""Installed plugin packages in the registry (plugin-platform design §3): which calls run
their code, what a taken name or signature does, the off switch, and what a lookup says
about a package that cannot be used."""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import struct
import subprocess
import sys
import tomllib
import zipfile
import zlib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

import archivey.formats
from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ArchiveyUsageError,
    FormatDetectionError,
    FormatPolicy,
    PackageNotInstalledError,
    UnsupportedFeatureError,
    detect_format,
    format_availability,
    open_archive,
)
from archivey.cli import version_report
from archivey.cli.main import main
from archivey.core import list_known_formats, list_supported_formats
from archivey.formats import (
    IndexedFormatHandler,
    Magic,
    ProviderInfo,
    ProviderStatus,
    ReaderContext,
    SequentialFormatHandler,
    SequentialReader,
    list_providers,
    load_provider,
    register_format,
)
from archivey.internal import autoload, discovery
from archivey.internal.format_adapter import registration_scope
from archivey.internal.registry import get_registry
from archivey.testing import (
    FormatSample,
    check_extraction_stays_inside,
    check_not_detected,
    check_sample,
)
from archivey.types import FormatSupport
from tests.plugin_packages import (
    ACE_MAGIC,
    ACE_MANIFEST,
    RECORD_RUN,
    ace_package,
    install,
)

ACE = ArchiveFormat("ace")
DATA = ACE_MAGIC + b"hello"
POINT = "ace = ace_plugin"


def _config(**policy: Any) -> ArchiveyConfig:
    return ArchiveyConfig(formats=FormatPolicy(**policy), always_probe_content=True)


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A directory on ``sys.path`` to install in. ``_load()`` then does what the
    registry's first use does."""
    path = tmp_path / "site"
    path.mkdir()
    monkeypatch.syspath_prepend(str(path))
    monkeypatch.delenv(autoload.SWITCH, raising=False)
    before = set(sys.modules)
    exposing = discovery._exposing
    exposing.cache_clear()
    with registration_scope():
        autoload._state.packages.clear()
        yield path
    exposing.cache_clear()
    for name in set(sys.modules) - before:
        if name.startswith(("ace_", "archivey_toya")):
            del sys.modules[name]


def _load() -> None:
    autoload.register_installed(get_registry())


def _format(data: bytes, config: ArchiveyConfig | None = None) -> ArchiveFormat | None:
    try:
        return detect_format(io.BytesIO(data), config=config).format
    except FormatDetectionError:
        return None


def _provider(name: str = "archivey-ace") -> ProviderInfo:
    (info,) = [p for p in list_providers() if p.name == name]
    return info


# -- a package that works --------------------------------------------------------------


def test_an_installed_package_s_format_reads_like_any_other(site: Path) -> None:
    install(site, "archivey-ace", ace_package(), points=POINT)
    _load()
    assert ACE in list_known_formats()
    assert ACE in list_supported_formats()
    found = detect_format(io.BytesIO(DATA))
    assert (found.format, found.provider) == (ACE, "archivey-ace")
    with open_archive(io.BytesIO(DATA)) as archive:
        assert archive.format == ACE
        assert [m.name for m in archive] == ["a"]
        assert archive.read("a") == b"hello"
    with open_archive(io.BytesIO(DATA), format="ace") as archive:
        assert archive.read("a") == b"hello"
    assert _provider() == ProviderInfo(
        "archivey-ace", "1.2", ProviderStatus.LOADED, (ACE,)
    )


def test_building_a_policy_runs_no_code_of_a_format_it_lists(site: Path) -> None:
    manifest = ACE_MANIFEST + 'requires = ["lz4"]\n'
    install(site, "archivey-ace", ace_package(manifest), points=POINT)
    _load()
    with pytest.raises(ArchiveyUsageError, match="AceHandler, which requires lz4"):
        FormatPolicy(only={ACE.container}, exclude_libraries={"lz4"})
    assert "ace_plugin" not in sys.modules


# -- which calls run its code ----------------------------------------------------------

# One script, run in a fresh process for each order of the calls. It prints what ran
# after each call.
_RECORDER = """
import builtins, io, json, sys, zipfile
import archivey
from archivey import ArchiveyConfig, ContainerFormat, FormatPolicy, detect_format
from archivey import format_availability
from archivey import open_archive
from archivey.core import list_supported_formats
from archivey.exceptions import ArchiveyError
from archivey.formats import list_providers

z = io.BytesIO()
with zipfile.ZipFile(z, "w") as f:
    f.writestr("a", b"x")
files = {"zip": z.getvalue(), "ace": b"ACEP\\0\\1hello", "guess": b"ace by probe" * 9}
policies = {
    "default": FormatPolicy(),
    "barred": FormatPolicy(providers={"archivey"}),
    "common": FormatPolicy.COMMON,
    "named": FormatPolicy(providers={"archivey", "archivey-ace"}),
    "excluded": FormatPolicy(exclude={ContainerFormat("ace")}),
}


def step(name):
    policy, _, what = name.partition(":")
    # A probe runs only for its own extension otherwise.
    config = ArchiveyConfig(formats=policies[policy], always_probe_content=True)
    if what == "query":
        for fmt in ("zip", "ace"):
            format_availability(fmt, config=config)
        list_supported_formats(config=config)
        assert "archivey-ace" in [p.name for p in list_providers()]
        return "ok"
    if what == "detect":
        for data in files.values():
            try:
                detect_format(io.BytesIO(data), config=config)
            except ArchiveyError:
                pass
        return "ok"
    try:
        with open_archive(io.BytesIO(files[what]), config=config) as archive:
            archive.read("a")
        return "read"
    except ArchiveyError as exc:
        return type(exc).__name__


ran = builtins.__dict__.setdefault("_archivey_test_ran", [])
out = []
for name in json.loads(sys.argv[1]):
    result = step(name)
    out.append([name, result, list(ran)])
    ran.clear()
print(json.dumps(out))
"""


def _run(site: Path, script: str, argument: str, env: Mapping[str, str] = {}) -> str:
    """What ``script`` prints in a fresh process that finds the packages of ``site``."""
    source = str(Path(archivey.__file__).parents[1])
    done = subprocess.run(
        [sys.executable, "-c", script, argument],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join((str(site), source)),
            autoload.SWITCH: "1",
            **env,
        },
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _record(
    site: Path, *steps: str, env: Mapping[str, str] = {}
) -> list[tuple[str, str, list[str]]]:
    out = _run(site, _RECORDER, json.dumps(steps), env)
    return [(name, result, ran) for name, result, ran in json.loads(out)]


_PROBE = """
from archivey.detection import DetectionConfidence as C


def is_ace(prefix):
    return C.PROBABLE if prefix.startswith(b"ace by probe") else C.REJECTED
"""


@pytest.fixture
def probing_site(site: Path) -> Path:
    install(
        site,
        "archivey-ace",
        ace_package(
            # The second module is the package's own code too.
            ACE_MANIFEST
            + 'probe = "ace_plugin.probe:is_ace"\nrequires = ["ace_helpers.fast"]\n',
            {
                "ace_plugin/probe.py": _PROBE,
                "ace_helpers/__init__.py": "",
                "ace_helpers/fast.py": "",
            },
        ),
        points=POINT,
    )
    return site


_NO_CODE = [
    "default:query",
    "barred:query",
    "common:query",
    "barred:detect",
    "common:detect",
    "barred:zip",
    "barred:ace",
    "barred:guess",
    "common:zip",
    "common:ace",
    "common:guess",
    "default:zip",
]


@pytest.mark.parametrize("order", [1, -1], ids=["forward", "backward"])
def test_no_code_runs_before_a_policy_allows_it(probing_site: Path, order: int) -> None:
    results = _record(probing_site, *_NO_CODE[::order])
    assert {name: ran for name, _, ran in results if ran} == {}
    assert {name for name, result, _ in results if result == "read"} == {
        "barred:zip",
        "common:zip",
        "default:zip",
    }


def test_an_allowed_package_runs_only_what_the_call_needs(probing_site: Path) -> None:
    # A signature identifies it, so the probe is not asked.
    assert _record(probing_site, "named:ace", "barred:ace", "default:ace") == [
        ("named:ace", "read", ["ace_plugin", "ace_plugin.reader"]),
        ("barred:ace", "FormatDetectionError", []),
        ("default:ace", "read", []),
    ]
    # The package's check is needed to name the file, whatever the format policy says
    # of the format it finds.
    ((_, result, ran),) = _record(probing_site, "excluded:guess")
    assert result != "read"
    assert ran == ["ace_plugin", "ace_plugin.probe"]


def test_a_library_a_package_needs_is_found_without_running_it(site: Path) -> None:
    manifest = ACE_MANIFEST + 'requires = ["ace_library"]\n'
    install(site, "archivey-ace", ace_package(manifest), points=POINT)
    _load()
    availability = format_availability("ace")
    assert availability.support is FormatSupport.NONE
    assert [m.name for m in availability.missing] == ["ace_library"]


def test_a_probe_does_not_run_when_a_library_it_needs_is_barred(site: Path) -> None:
    install(
        site,
        "archivey-ace",
        ace_package(
            ACE_MANIFEST
            + 'probe = "ace_plugin.probe:is_ace"\nrequires = ["ace_library"]\n',
            {"ace_plugin/probe.py": _PROBE},
        ),
        points=POINT,
    )
    install(site, "ace-library", {"ace_library.py": ""})
    _load()
    guess = b"ace by probe" * 9
    for policy in ({"exclude_libraries": {"ace_library"}}, {"only_libraries": set()}):
        assert _format(guess, _config(**policy)) is None
        assert "ace_plugin" not in sys.modules
        assert "ace_library" not in sys.modules
    assert _format(guess, _config()) == ACE


@pytest.mark.parametrize("error", ["ImportError", "OSError"])
def test_a_probe_whose_module_does_not_load_is_no_match(site: Path, error: str) -> None:
    # An ``OSError`` is what ``ctypes`` raises for a shared library that is not there.
    # A probe that runs may let one through from the source; this one is the package's.
    files = {"ace_plugin/probe.py": f"raise {error}('no such library')\n"}
    manifest = ACE_MANIFEST + 'probe = "ace_plugin.probe:is_ace"\n'
    install(site, "archivey-ace", ace_package(manifest, files), points=POINT)
    _load()
    assert _format(b"some other file" * 9, _config()) is None


# -- a plugin adds, and takes nothing over ---------------------------------------------


def _ace_with(old: str, new: str) -> dict[str, str]:
    assert old in ACE_MANIFEST
    return ace_package(ACE_MANIFEST.replace(old, new))


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ('"ace"', '"zip"', "built-in"),
        ('"ace"', '"gz"', "built-in"),
        ('"ace"', '"seven_z"', "built-in"),
        ('"ace"', '"tar.gz"', "already names"),
        ('"414345500001"', '"504b0304"', "ZIP's"),
        ('"414345500001"', '"1f8b"', "GZ's"),
        ('"ace"', '"ace"\nsalvage = true', "archivey's own packages"),
    ],
)
def test_what_a_plugin_cannot_have_refuses_the_format(
    site: Path, old: str, new: str, problem: str
) -> None:
    before = list_known_formats()
    install(site, "archivey-ace", _ace_with(old, new), points=POINT)
    _load()
    info = _provider()
    assert (info.status, info.formats) == (ProviderStatus.REFUSED, ())
    assert problem in info.problems[0]
    assert list_known_formats() == before


def test_a_taken_extension_is_left_out_alone(site: Path) -> None:
    files = _ace_with('[".ace"]', '[".ISO", ".ace"]')
    install(site, "archivey-ace", files, points=POINT)
    _load()
    info = _provider()
    assert info.status is ProviderStatus.LOADED
    assert len(info.problems) == 1
    assert "'.ISO'" in info.problems[0]
    assert get_registry().extension_map()[".iso"] == ArchiveFormat("iso")
    assert get_registry().extension_map()[".ace"] == ACE


def test_a_sequential_format_s_taken_pair_leaves_its_extension_out(site: Path) -> None:
    files = ace_package(
        ACE_MANIFEST.replace('[".ace"]', '[".tar", ".ace"]') + "sequential = true\n"
    )
    install(site, "archivey-ace", files, points=POINT)
    _load()
    extensions = get_registry().extension_map()
    assert extensions[".tar.gz"] == ArchiveFormat.TAR_GZ
    assert extensions[".ace.gz"] == ArchiveFormat("ace", "gz")
    assert len(_provider().problems) == 1


def test_an_extension_with_a_taken_one_s_start_is_kept(site: Path) -> None:
    """``.thing.part`` is no pair made from ``.thing``, whoever has it."""
    other = {
        name.replace("ace_plugin", "ace_other"): text.replace("ace_plugin", "ace_other")
        .replace('name = "ace"', 'name = "thing"')
        .replace("414345500001", "5448494e47")
        .replace('[".ace"]', '[".thing.part"]')
        for name, text in ace_package().items()
    }
    install(site, "archivey-aaa", other, points="ace = ace_other")
    files = _ace_with('[".ace"]', '[".thing", ".thing.part"]')
    install(site, "archivey-ace", files, points=POINT)
    _load()
    extensions = get_registry().extension_map()
    assert extensions[".thing"] == ACE
    assert extensions[".thing.part"] == ArchiveFormat("thing")
    assert len(_provider().problems) == 1


def test_a_core_signature_at_another_offset_comes_first(site: Path) -> None:
    """A longer signature elsewhere in a ZIP: the owner decides before the length."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("mimetype", b"application/epub+zip")
    files = _ace_with(
        'offset = 0, hex = "414345500001"',
        f'offset = 30, hex = "{b"mimetypeapplication/epub+zip".hex()}"',
    )
    install(site, "archivey-ace", files, points=POINT)
    _load()
    assert data.getvalue()[30:58] == b"mimetypeapplication/epub+zip"
    assert _format(data.getvalue()) == ArchiveFormat.ZIP


def test_the_first_package_by_name_keeps_a_name_both_add(site: Path) -> None:
    other = {
        name.replace("ace_plugin", "ace_other"): text.replace("ace_plugin", "ace_other")
        for name, text in ace_package().items()
    }
    install(site, "archivey-ace", ace_package(), points=POINT)
    install(site, "archivey-aaa", other, points="ace = ace_other")
    _load()
    assert _provider("archivey-aaa").formats == (ACE,)
    assert _provider().status is ProviderStatus.REFUSED
    assert "already registered" in _provider().problems[0]
    assert detect_format(io.BytesIO(DATA)).provider == "archivey-aaa"


@pytest.mark.parametrize("sequential", [False, True])
def test_a_longer_signature_goes_first_within_one_package(
    site: Path, sequential: bool
) -> None:
    kind = "sequential = true\n" if sequential else ""
    more = (
        ACE_MANIFEST
        + kind
        + '\n[[format]]\nname = "ace-long"\nhandler = "ace_plugin.reader:AceHandler"\n'
        'signatures = [{ offset = 0, hex = "41434550000177" }]\n' + kind
    )
    install(site, "archivey-ace", ace_package(more), points=POINT)
    _load()
    if sequential:
        for data, name in ((DATA, "ace"), (ACE_MAGIC + b"w" * 9, "ace-long")):
            packed = io.BytesIO(gzip.compress(data))
            assert detect_format(packed).format == ArchiveFormat(name, "gz")
    assert detect_format(io.BytesIO(DATA)).format == ACE
    assert detect_format(io.BytesIO(ACE_MAGIC + b"w" * 9)).format == ArchiveFormat(
        "ace-long"
    )


class _Ace(IndexedFormatHandler):
    format = ACE

    def open(self, source: Any, context: Any) -> Any:
        raise NotImplementedError


def test_a_program_cannot_pass_its_code_for_a_package_s(site: Path) -> None:
    install(site, "archivey-ace", ace_package(), points=POINT)
    _load()
    with pytest.raises(ArchiveyUsageError, match="installed package"):
        register_format(_Ace, provider="archivey_ace")
    with pytest.raises(ArchiveyUsageError, match="already registered"):
        register_format(_Ace, provider="mine")


_CLAIM_FIRST = """
import json, sys
from archivey.formats import CodecHandler, IndexedFormatHandler
from archivey.formats import register_codec, register_format
from archivey.exceptions import ArchiveyUsageError
from archivey.types import ArchiveFormat, StreamFormat


class Mine(IndexedFormatHandler):
    format = ArchiveFormat("mine")

    def open(self, source, context):
        raise NotImplementedError


class MineCodec(CodecHandler):
    stream_format = StreamFormat("minec")
    extensions = (".minec",)

    def open(self, call):
        raise NotImplementedError


register, handler = {
    "format": (register_format, Mine),
    "codec": (register_codec, MineCodec),
}[sys.argv[1]]
try:
    register(handler, provider="archivey-ace")
except ArchiveyUsageError as exc:
    print(exc)
else:
    print("accepted")
"""


@pytest.mark.parametrize("what", ["format", "codec"])
def test_a_registration_that_comes_first_does_not_pass_for_a_package_either(
    site: Path, what: str
) -> None:
    install(site, "archivey-ace", ace_package(), points=POINT)
    assert "an installed package that adds" in _run(site, _CLAIM_FIRST, what)


# -- a package that cannot be used -----------------------------------------------------


def _refused_by_name() -> PackageNotInstalledError:
    """The error of an open by name, the same however the name is given."""
    errors: list[PackageNotInstalledError] = []
    for fmt in ("ace", "ACE", ACE):
        with pytest.raises(PackageNotInstalledError) as caught:
            open_archive(io.BytesIO(DATA), format=fmt)
        errors.append(caught.value)
    assert len({str(e) for e in errors}) == 1
    availability = format_availability("ace")
    assert availability.support is FormatSupport.NONE
    assert availability.missing == errors[0].missing
    return errors[0]


def test_an_incompatible_package_is_named_with_both_versions(site: Path) -> None:
    install(site, "archivey-ace", _ace_with('"1.0"', '"7.2"'), points=POINT)
    _load()
    assert _provider().status is ProviderStatus.INCOMPATIBLE
    error = _refused_by_name()
    for part in ("archivey-ace 1.2", "7.2", "1.0"):
        assert part in str(error)
    # A policy may name the format, as one written where the package works does.
    config = _config(exclude={ACE.container})
    assert _format(DATA, config) is None
    # The name is free for a program that reads the format itself.
    register_format(_Ace)
    assert format_availability("ace").support is FormatSupport.FULL


def test_a_package_in_use_without_one_of_its_formats_says_which(site: Path) -> None:
    second = """
[[format]]
name = "acetwo"
extensions = [".ace2"]
signatures = [{ offset = 0, hex = "504b0304" }]
handler = "ace_plugin.reader:AceHandler"
"""
    manifest = ACE_MANIFEST.replace('[".ace"]', '[".ace", ".iso"]') + second
    install(site, "archivey-ace", ace_package(manifest), points=POINT)
    _load()
    info = _provider()
    assert (info.status, info.formats) == (ProviderStatus.LOADED, (ACE,))
    assert len(info.problems) == 2
    with pytest.raises(PackageNotInstalledError) as caught:
        open_archive(io.BytesIO(DATA), format="acetwo")
    (missing,) = caught.value.missing
    assert missing == format_availability("acetwo").missing[0]
    assert missing.install_hint == ""
    assert "is loaded without this format" in missing.advice
    assert "ZIP's" in missing.advice
    assert ".iso" not in str(caught.value)
    assert "cannot be used" not in str(caught.value)


@pytest.mark.parametrize("name", ["foo_bar", "FOO-BAR"])
def test_a_spelling_of_a_format_in_use_is_an_unknown_name(
    site: Path, name: str
) -> None:
    files = _ace_with('"ace"', '"foo-bar"')
    reader = files["ace_plugin/reader.py"]
    files["ace_plugin/reader.py"] = reader.replace('Format("ace")', 'Format("foo-bar")')
    install(site, "archivey-ace", files, points=POINT)
    _load()
    with open_archive(io.BytesIO(DATA), format="foo_bar") as archive:
        assert archive.read("a") == b"hello"
    with pytest.raises(ArchiveyUsageError):
        open_archive(io.BytesIO(DATA), format=ArchiveFormat(name))
    with pytest.raises(ArchiveyUsageError):
        format_availability(ArchiveFormat(name))


_INTERRUPTED = """
import sys
from archivey.formats import disable_autoload, list_providers
from archivey.internal import autoload

find = autoload.find_plugins

def interrupted(only=None):
    raise KeyboardInterrupt

autoload.find_plugins = interrupted
try:
    list_providers()
except KeyboardInterrupt:
    autoload.find_plugins = find
disable_autoload()
print([p.status.value for p in list_providers() if p.name == "archivey-ace"])
"""


def test_an_interrupted_first_use_does_not_undo_the_switch(site: Path) -> None:
    install(site, "archivey-ace", ace_package(), points=POINT)
    assert _run(site, _INTERRUPTED, "") == "['not loaded']\n"


_CHANGED = """
import os
import sys
from archivey.formats import disable_autoload, list_providers


def ace():
    return [p.status.value for p in list_providers() if p.name == "archivey-ace"]

seen = ace()
os.environ["ARCHIVEY_PLUGIN_AUTOLOAD"] = sys.argv[1]
seen += ace()
try:
    disable_autoload()
    seen.append("off")
except Exception:
    seen.append("too late")
print(seen)
"""


@pytest.mark.parametrize(
    ("before", "after", "status", "said"),
    [("0", "1", "not loaded", "off"), ("1", "0", "loaded", "too late")],
)
def test_the_first_use_decides_for_the_process(
    site: Path, before: str, after: str, status: str, said: str
) -> None:
    install(site, "archivey-ace", ace_package(), points=POINT)
    out = _run(site, _CHANGED, after, {autoload.SWITCH: before})
    assert out == f"{[status, status, said]}\n"


def test_an_unknown_name_stays_a_usage_error(site: Path) -> None:
    install(site, "archivey-ace", _ace_with('"1.0"', '"7.2"'), points=POINT)
    _load()
    for fmt in ("aceo", ArchiveFormat("aceo")):
        with pytest.raises(ArchiveyUsageError):
            open_archive(io.BytesIO(DATA), format=fmt)


def test_a_package_whose_name_another_has_is_refused_at_the_open(site: Path) -> None:
    install(site, "archivey-ace", ace_package(), points=POINT)
    other = site.parent / "other"
    other.mkdir()
    sys.path.append(str(other))
    install(other, "rival", {"ace_plugin.py": RECORD_RUN})
    _load()
    with pytest.raises(PackageNotInstalledError, match="rival") as caught:
        open_archive(io.BytesIO(DATA))
    assert caught.value.missing[0].name == "archivey-ace"
    assert "ace_plugin" not in sys.modules
    # The query says it without an open.
    assert _provider().status is ProviderStatus.REFUSED
    assert "rival" in _provider().problems[-1]


def test_a_format_of_two_plugins_with_one_import_name_is_known_by_name(
    site: Path,
) -> None:
    other = site.parent / "other"
    other.mkdir()
    sys.path.append(str(other))
    install(site, "ace-alpha", ace_package(), points=POINT)
    install(other, "ace-beta", ace_package(), points=POINT)
    _load()
    with pytest.raises(PackageNotInstalledError, match="ace-beta has a package"):
        open_archive(io.BytesIO(DATA), format="ace")


def test_the_policy_knows_the_package_of_a_format_that_cannot_be_used(
    site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(site, "archivey-ace", ace_package(), points=POINT)
    monkeypatch.setenv(autoload.SWITCH, "0")
    _load()
    # The policy is checked first, then the package.
    with pytest.raises(PackageNotInstalledError, match="load_provider"):
        open_archive(
            io.BytesIO(DATA),
            format="ace",
            config=_config(providers={"archivey", "archivey-ace"}),
        )
    with pytest.raises(UnsupportedFeatureError, match="does not list 'archivey-ace'"):
        open_archive(
            io.BytesIO(DATA), format="ace", config=_config(providers={"archivey"})
        )


def test_a_reader_whose_module_registers_it_too_is_told_so(site: Path) -> None:
    module = (
        "from archivey.formats import register_format\n"
        "from ace_plugin.reader import AceHandler\n"
        "register_format(AceHandler)\n"
    )
    manifest = ACE_MANIFEST.replace("ace_plugin.reader:", "ace_plugin.both:")
    files = ace_package(manifest, {"ace_plugin/both.py": module})
    install(site, "archivey-ace", files, points=POINT)
    _load()
    with pytest.raises(
        ArchiveyUsageError, match="by the manifest of the .* archivey-ace"
    ):
        open_archive(io.BytesIO(DATA))


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ("uses_encoding = True", "encoding"),
        ("supports_password = True", "password"),
        ('extensions = (".ace", ".ark")', "extensions"),
        ('magic = (Magic(0, b"ACEP\\0\\1"), Magic(0, b"ARK!"))', "signatures"),
        ('requires = ("ace_library",)', "requires"),
        ("probe = staticmethod(lambda prefix: None)", "probe"),
        ('non_seekable_reason = "its index is at the end"', "non_seekable_reason"),
    ],
)
def test_a_handler_s_setting_the_manifest_leaves_out_is_refused(
    site: Path, line: str, key: str
) -> None:
    more = f"\n\nclass More(AceHandler):\n    {line}\n"
    base = ace_package()["ace_plugin/reader.py"].removeprefix(RECORD_RUN)
    manifest = ACE_MANIFEST.replace(":AceHandler", ":More")
    files = ace_package(manifest, {"ace_plugin/reader.py": base + more})
    install(site, "archivey-ace", files, points=POINT)
    _load()
    with pytest.raises(PackageNotInstalledError, match=rf"\({key} in the manifest\)"):
        open_archive(io.BytesIO(DATA))


@pytest.mark.parametrize(
    "line", ['magic = (b"ACEP",)', "requires = None", "extensions = ([],)"]
)
def test_a_handler_s_setting_of_a_wrong_type_is_refused(site: Path, line: str) -> None:
    more = f"\n\nclass More(AceHandler):\n    {line}\n"
    base = ace_package()["ace_plugin/reader.py"].removeprefix(RECORD_RUN)
    manifest = ACE_MANIFEST.replace(":AceHandler", ":More")
    files = ace_package(manifest, {"ace_plugin/reader.py": base + more})
    install(site, "archivey-ace", files, points=POINT)
    _load()
    with pytest.raises(PackageNotInstalledError, match="archivey-ace.*cannot read"):
        open_archive(io.BytesIO(DATA))


def test_the_manifest_may_say_more_than_the_handler(site: Path) -> None:
    manifest = (
        ACE_MANIFEST.replace('[".ace"]', '[".ace", ".ark"]') + "encoding = true\n"
    )
    install(site, "archivey-ace", ace_package(manifest), points=POINT)
    _load()
    with open_archive(io.BytesIO(DATA)) as archive:
        assert archive.read("a") == b"hello"


def test_a_file_nothing_reads_points_at_a_package_with_a_problem(site: Path) -> None:
    install(site, "archivey-ace", ace_package(None), points=POINT)
    _load()
    with pytest.raises(
        FormatDetectionError, match=r"archivey-ace\b.* ha.*list_providers"
    ):
        open_archive(io.BytesIO(DATA))


@pytest.mark.parametrize(
    ("names", "said"),
    [(["a"], "installed package a has formats"), (["a", "b"], "packages a, b have")],
)
def test_the_packages_with_a_problem_are_counted(
    monkeypatch: pytest.MonkeyPatch, names: list[str], said: str
) -> None:
    monkeypatch.setattr(autoload, "with_problems", lambda: names)
    with pytest.raises(FormatDetectionError, match=said):
        open_archive(io.BytesIO(DATA))


@pytest.mark.parametrize(
    ("reader", "message"),
    [
        ("import ace_missing\n", "ace_missing"),
        ("class AceHandler: pass\n", "IndexedFormatHandler"),
        (
            """
from archivey.formats import IndexedFormatHandler
from archivey.types import ArchiveFormat

class AceHandler(IndexedFormatHandler):
    format = ArchiveFormat("ace2")
    def open(self, source, context): pass
""",
            "does not read",
        ),
    ],
)
def test_a_reader_that_is_not_what_the_manifest_says_does_not_open(
    site: Path, reader: str, message: str
) -> None:
    files = ace_package(more={"ace_plugin/reader.py": reader})
    install(site, "archivey-ace", files, points=POINT)
    _load()
    with pytest.raises(PackageNotInstalledError, match=message):
        open_archive(io.BytesIO(DATA))


# -- the off switch --------------------------------------------------------------------


def test_the_switch_leaves_the_package_out_until_it_is_named(
    site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(site, "archivey-ace", ace_package(), points=POINT)
    monkeypatch.setenv(autoload.SWITCH, "0")
    _load()
    assert ACE not in list_known_formats()
    assert _format(DATA) is None
    info = _provider()
    assert (info.status, info.formats) == (ProviderStatus.NOT_LOADED, ())
    # Not the hint to install it.
    message = str(_refused_by_name())
    assert "load_provider('archivey-ace')" in message
    assert "pip install" not in message

    load_provider("archivey_ace")
    load_provider("archivey-ace")
    assert _provider().status is ProviderStatus.LOADED
    with open_archive(io.BytesIO(DATA)) as archive:
        assert archive.read("a") == b"hello"


@pytest.mark.parametrize(
    ("value", "off"),
    [("0", True), ("false", True), ("off", True), ("", False), ("1", False)],
)
def test_the_environment_variable(
    monkeypatch: pytest.MonkeyPatch, value: str, off: bool
) -> None:
    monkeypatch.setenv(autoload.SWITCH, value)
    monkeypatch.setattr(autoload._state, "listed", False)
    assert autoload.is_off() is off


def test_load_provider_says_why_it_cannot(site: Path) -> None:
    install(site, "archivey-ace", _ace_with('"1.0"', '"7.2"'), points=POINT)
    with pytest.raises(PackageNotInstalledError, match=r"7\.2"):
        load_provider("archivey-ace")
    with pytest.raises(
        PackageNotInstalledError, match="no installed package"
    ) as caught:
        load_provider("archivey-zebra")
    assert caught.value.missing[0].install_hint == "pip install archivey-zebra"
    with pytest.raises(ArchiveyUsageError):
        load_provider("not a name")


def test_turning_it_off_works_before_the_first_use_only(probing_site: Path) -> None:
    code = (
        "import archivey, archivey.core, archivey.formats as f\n"
        "from archivey import ArchiveyUsageError\n"
        "{first}\n"
        "print(f.ArchiveFormat('ace') in archivey.core.list_known_formats())\n"
        "try:\n    f.disable_autoload(); print('off')\n"
        "except ArchiveyUsageError: print('late')\n"
    )

    def run(first: str) -> list[str]:
        source = str(Path(archivey.__file__).parents[1])
        env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(probing_site), source))}
        env.pop(autoload.SWITCH, None)
        done = subprocess.run(
            [sys.executable, "-c", code.format(first=first)],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        return done.stdout.split()

    assert run("") == ["True", "late"]
    assert run("f.disable_autoload()") == ["False", "off"]


# -- what people read ------------------------------------------------------------------


def test_the_version_report_lists_the_packages(
    site: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(version_report, "unimportable_packages", lambda skip=(): {})
    main(["--version", "-v"])
    assert "plugin packages" not in capsys.readouterr().out
    install(site, "archivey-ace", ace_package(), points=POINT)
    newer = {
        name.replace("ace_plugin", "ace_newer"): text.replace('"1.0"', '"7.2"')
        for name, text in ace_package().items()
    }
    install(site, "ace-newer", newer, points="ace = ace_newer")
    _load()
    main(["--version", "-v"])
    out = capsys.readouterr().out.split("\nplugin packages\n")[1].split("\n\n")[0]
    lines = out.splitlines()
    assert "  archivey-ace 1.2: ace" in lines
    assert "  ace-newer 1.2: incompatible" in lines
    assert "7.2" in out


def _guide_block(language: str, has: str) -> str:
    """The plugin guide's one code block in ``language`` with ``has`` in it."""
    guide = Path(__file__).parents[1] / "docs" / "adding-a-format.md"
    text = guide.read_text(encoding="utf-8")
    blocks = re.findall(rf"^```{language}\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)
    (found,) = [block for block in blocks if has in block]
    return found


def _toya(files: Mapping[str, bytes], encoding: str = "utf-8") -> bytes:
    names = [name.encode(encoding) for name in files]
    start = 12 + sum(2 + len(name) + 17 for name in names)
    index = data = b""
    for name, body in zip(names, files.values(), strict=True):
        index += struct.pack("<H", len(name)) + name
        at = start + len(data)
        index += struct.pack("<BIIQ", 0, len(body), zlib.crc32(body), at)
        data += body
    return b"TOYARC1\n" + struct.pack("<I", len(files)) + index + data


def test_the_guide_s_package_works_as_written(site: Path) -> None:
    project = tomllib.loads(_guide_block("toml", 'name = "archivey-toya"'))["project"]
    ((point, package),) = project["entry-points"]["archivey.plugins"].items()
    module, call, after = _guide_block(
        "python", "\nregister_format(ToyHandler)\n"
    ).partition("register_format(ToyHandler)\n")
    assert call and not after
    files = {
        f"{package}/__init__.py": "",
        f"{package}/archivey-manifest.toml": _guide_block("toml", 'api = "1.0"'),
        f"{package}/reader.py": module,
    }
    install(site, project["name"], files, points=f"{point} = {package}")
    _load()
    assert _provider(project["name"]).problems == ()
    content = {"a.txt": b"hello", "docs/b.bin": bytes(1000)}
    check_sample(FormatSample(_toya(content), "toya", content))
    check_not_detected("toya")
    check_extraction_stays_inside(lambda name: _toya({name: b"x"}), "toya")
    # The manifest's ``encoding`` reaches the reader.
    data = _toya({"caf\xe9": b""}, "latin-1")
    config = ArchiveyConfig(fallback_encoding="latin-1")
    with open_archive(io.BytesIO(data), config=config) as archive:
        assert [member.name for member in archive.members()] == ["caf\xe9"]


def test_the_guide_s_one_pass_reader_works_as_written() -> None:
    space: dict[str, Any] = {}
    exec(_guide_block("python", "class ToysReader("), space)  # noqa: S102

    class ToysHandler(SequentialFormatHandler):
        format = ArchiveFormat("toys")
        extensions = (".toys",)
        magic = (Magic(0, b"TSF"), Magic(0, b"TSL"), Magic(0, b"TSE"))
        uses_encoding = True

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return space["ToysReader"](context)

    def header(code: bytes, name: bytes, body: bytes) -> bytes:
        return struct.pack(
            "<2scHII", b"TS", code, len(name), len(body), zlib.crc32(body)
        )

    content = {"a.txt": b"hello", "docs/b.bin": bytes(1000)}
    data = b""
    for name, body in content.items():
        raw = name.encode()
        data += header(b"F", raw, body) + raw + body + bytes(-len(body) % 4)
    data += header(b"E", b"", b"")
    with registration_scope():
        register_format(ToysHandler)
        check_sample(FormatSample(data, "toys", content))
