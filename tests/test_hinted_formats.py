"""The hint table (plugin-platform design §4): a format archivey knows and a package of
its own reads. Whatever is installed, its files are recognised, and are read by that
package or refused with what to do."""

from __future__ import annotations

import dataclasses
import gzip
import importlib
import io
import sys
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ArchiveyUsageError,
    ContainerFormat,
    FormatDetectionError,
    FormatPolicy,
    PackageNotInstalledError,
    StreamFormat,
    UnsupportedFeatureError,
    detect_format,
    format_availability,
    open_archive,
)
from archivey.core import (
    list_known_formats,
    list_known_libraries,
    list_supported_formats,
)
from archivey.formats import (
    IndexedFormatHandler,
    Magic,
    ProviderStatus,
    disable_autoload,
    list_providers,
    load_provider,
    register_codec,
    register_format,
)
from archivey.internal import autoload, discovery, format_table
from archivey.internal.format_table import HandlerEntry
from archivey.internal.plugin_registration import register_hint, registration_scope
from archivey.internal.registry import get_registry
from archivey.types import FormatSupport, TrailerSignature
from tests.moved_formats import OUR_PROVIDERS
from tests.plugin_packages import ACE_MAGIC, ACE_MANIFEST, ace_package, install
from tests.streams_util import SourceStop, StoppingSource
from tests.test_codec_api import ToyHandler, toy_compress

ACE = ArchiveFormat("ace")
ACE_GZ = ArchiveFormat("ace", StreamFormat.GZIP)
DATA = ACE_MAGIC + b"hello"
OWNER = "archivey-ace"
HINT = HandlerEntry(OWNER, ACE, extensions=(".ace",), magic=((0, ACE_MAGIC),))
SEQUENTIAL = HandlerEntry(
    OWNER, ACE, extensions=(".ace",), magic=((0, ACE_MAGIC),), sequential=True
)


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A directory on ``sys.path`` to install in, and a registry that knows no ace."""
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


@pytest.fixture
def hint(site: Path) -> None:
    register_hint(get_registry(), HINT)


def _load() -> None:
    autoload.register_installed(get_registry())


def _only_archivey() -> ArchiveyConfig:
    return ArchiveyConfig(formats=FormatPolicy(providers=OUR_PROVIDERS))


# -- the package is missing ------------------------------------------------------------


@pytest.mark.usefixtures("hint")
def test_a_file_is_recognised_and_refused_with_what_to_install(tmp_path: Path) -> None:
    found = detect_format(io.BytesIO(DATA))
    assert (found.format, found.provider) == (ACE, OWNER)
    named = tmp_path / "x.ace"
    named.write_bytes(b"no signature")
    assert detect_format(named).format == ACE
    for kwargs in ({}, {"format": "ace"}, {"format": ACE}):
        with pytest.raises(
            PackageNotInstalledError, match="pip install archivey-ace"
        ) as info:
            open_archive(io.BytesIO(DATA), **kwargs)
        assert info.value.source_format == ACE
        assert [m.name for m in info.value.missing] == [OWNER]
    availability = format_availability(ACE)
    assert availability.support is FormatSupport.NONE
    assert availability.missing == info.value.missing
    assert ACE in list_known_formats()
    assert ACE not in list_supported_formats()


def test_a_format_read_in_one_pass_is_known_inside_a_stream(site: Path) -> None:
    register_hint(get_registry(), SEQUENTIAL)
    data = gzip.compress(DATA)
    # Never the plain ``.gz`` of an unknown file, with the package or without it.
    for config in (None, _only_archivey()):
        assert detect_format(io.BytesIO(data), config=config).format == ACE_GZ
    with pytest.raises(PackageNotInstalledError, match="pip install archivey-ace"):
        open_archive(io.BytesIO(data))
    assert format_availability("ace.gz").format == ACE_GZ


@pytest.mark.usefixtures("hint")
def test_a_policy_may_name_the_format_and_refuses_it_first() -> None:
    for policy in (
        FormatPolicy(exclude={ContainerFormat("ace")}),
        FormatPolicy(providers=OUR_PROVIDERS),
        FormatPolicy.COMMON,
    ):
        assert not policy.allows(ACE)
        config = ArchiveyConfig(formats=policy)
        assert detect_format(io.BytesIO(DATA), config=config).format == ACE
        with pytest.raises(UnsupportedFeatureError, match="does not allow"):
            open_archive(io.BytesIO(DATA), config=config)
    assert FormatPolicy(only={ContainerFormat("ace")}).allows(ACE)


def test_the_packages_it_reads_with_are_known(site: Path) -> None:
    entry = HandlerEntry(OWNER, ACE, magic=((0, ACE_MAGIC),), requires=("ace_codec",))
    register_hint(get_registry(), entry)
    assert "ace_codec" in list_known_libraries()
    policy = FormatPolicy(exclude_libraries={"ace_codec"})
    assert policy.allows(ACE)
    with pytest.raises(ArchiveyUsageError, match="archivey-ace, which requires"):
        FormatPolicy(only={ACE.container}, exclude_libraries={"ace_codec"})


# -- the package is installed ----------------------------------------------------------


@pytest.mark.parametrize("installed", [False, True])
def test_a_plugin_s_stream_around_it_is_the_pair_under_every_policy(
    site: Path, installed: bool
) -> None:
    register_hint(get_registry(), SEQUENTIAL)
    register_codec(ToyHandler, provider="toy-dist")
    if installed:
        manifest = ACE_MANIFEST + "sequential = true\n"
        install(site, OWNER, ace_package(manifest), points="ace = ace_plugin")
        _load()
    pair = ArchiveFormat("ace", StreamFormat("toy"))
    names = {"archivey", "toy-dist"}
    for policy in (
        FormatPolicy(),
        FormatPolicy(providers={*names, OWNER} if installed else names),
        FormatPolicy(providers=names),
    ):
        config = ArchiveyConfig(formats=policy)
        data = toy_compress(DATA)
        assert detect_format(io.BytesIO(data), config=config).format == pair
        if policy.providers == names:
            with pytest.raises(UnsupportedFeatureError, match="does not list 'archiv"):
                open_archive(io.BytesIO(data), config=config)
    assert "ace_plugin" not in sys.modules


@pytest.mark.parametrize("installed", [False, True])
def test_every_signal_of_the_table_counts_with_the_package_too(
    site: Path, installed: bool
) -> None:
    """A trailer, one that outranks a stream's signature, and a signature behind an
    executable stub: a manifest holds none of these."""
    trailers = (
        TrailerSignature(16, b"ace ends", ACE),
        TrailerSignature(16, b"ace wins", ACE, preempts=(ArchiveFormat.GZ,)),
    )
    hint = dataclasses.replace(
        HINT, trailers=trailers, behind_stub=True, stub_parser_scans=True
    )
    register_hint(get_registry(), hint)
    if installed:
        install(site, OWNER, ace_package(), points="ace = ace_plugin")
        _load()

    def found(data: bytes) -> ArchiveFormat | None:
        return detect_format(io.BytesIO(data)).format

    gz = gzip.compress(b"a block")
    assert found(b"?" * 100 + b"ace ends" + bytes(8)) == ACE
    assert found(gz + b"ace wins" + bytes(8)) == ACE
    assert found(b"MZ" + bytes(500) + DATA + bytes(100)) == ACE
    backend = get_registry().registered_reader(ACE)
    assert backend is not None and backend.SFX_PARSER_SCANS


@pytest.mark.usefixtures("hint")
def test_the_package_fills_the_place(site: Path) -> None:
    install(site, OWNER, ace_package(), points="ace = ace_plugin")
    _load()
    with open_archive(io.BytesIO(DATA)) as archive:
        assert archive.read("a") == b"hello"
    assert format_availability(ACE).support is FormatSupport.FULL
    assert list_known_formats().count(ACE) == 1
    (info,) = [p for p in list_providers() if p.name == OWNER]
    assert (info.status, info.formats, info.problems) == (
        ProviderStatus.LOADED,
        (ACE,),
        (),
    )


@pytest.mark.usefixtures("hint")
def test_a_barred_package_s_file_is_refused_and_runs_nothing(site: Path) -> None:
    install(site, OWNER, ace_package(), points="ace = ace_plugin")
    _load()
    config = _only_archivey()
    assert detect_format(io.BytesIO(DATA), config=config).format == ACE
    with pytest.raises(UnsupportedFeatureError, match="does not list 'archivey-ace'"):
        open_archive(io.BytesIO(DATA), config=config)
    assert "ace_plugin" not in sys.modules


_PROBE = {
    "ace_plugin/probe.py": """
from archivey.detection import DetectionConfidence as C

def is_ace(prefix):
    return C.PROBABLE if prefix[:1] == b"x" else C.REJECTED
"""
}
_PROBED = ACE_MANIFEST + 'probe = "ace_plugin.probe:is_ace"\n'


@pytest.mark.usefixtures("hint")
def test_an_excluded_format_is_detected_and_its_reader_does_not_run(site: Path) -> None:
    install(site, OWNER, ace_package(_PROBED, _PROBE), points="ace = ace_plugin")
    _load()
    path = site / "a.ace"
    path.write_bytes(b"x by probe" + bytes(100))
    config = ArchiveyConfig(formats=FormatPolicy(exclude={ACE.container}))
    assert detect_format(path, config=config).format == ACE
    with pytest.raises(UnsupportedFeatureError, match="exclude= lists"):
        open_archive(path, config=config)
    assert "ace_plugin.probe" in sys.modules
    assert "ace_plugin.reader" not in sys.modules


@pytest.mark.parametrize("hinted", [True, False])
def test_its_probe_comes_after_archivey_s_own(site: Path, hinted: bool) -> None:
    if hinted:
        register_hint(get_registry(), HINT)
    install(site, OWNER, ace_package(_PROBED, _PROBE), points="ace = ace_plugin")
    _load()
    config = ArchiveyConfig(always_probe_content=True)

    def found(data: bytes) -> ArchiveFormat | None:
        return detect_format(io.BytesIO(data), config=config).format

    assert found(zlib.compress(b"hello world " * 50)) == ArchiveFormat.ZLIB
    assert found(b"x" + bytes(100)) == ACE


@pytest.mark.parametrize("probe", [True, False])
@pytest.mark.usefixtures("hint")
def test_a_barred_package_s_content_probe_was_not_tried(
    site: Path, probe: bool
) -> None:
    files = ace_package(_PROBED, _PROBE) if probe else ace_package()
    install(site, OWNER, files, points="ace = ace_plugin")
    _load()
    config = dataclasses.replace(_only_archivey(), always_probe_content=True)
    with pytest.raises(FormatDetectionError) as info:
        detect_format(io.BytesIO(b"y" + bytes(600)), config=config)
    assert ("the plugin formats ACE (" in str(info.value)) is probe
    assert "ace_plugin.probe" not in sys.modules


@pytest.mark.parametrize("allowed", [True, False])
def test_a_missing_package_is_not_among_what_was_not_tried(
    site: Path, allowed: bool
) -> None:
    register_hint(get_registry(), SEQUENTIAL)
    register_codec(ToyHandler, provider="toy-dist")
    names = {*OUR_PROVIDERS, "toy-dist"} if allowed else OUR_PROVIDERS
    config = ArchiveyConfig(formats=FormatPolicy(providers=names))
    with pytest.raises(FormatDetectionError) as info:
        detect_format(io.BytesIO(bytes(600)), config=config)
    assert "ACE" not in str(info.value)
    assert ("the plugin formats TOY (" in str(info.value)) is not allowed
    if allowed:
        path = site / "a.ace.toy"
        path.write_bytes(bytes(600))
        assert detect_format(path, config=config).format == ArchiveFormat(
            "ace", StreamFormat("toy")
        )


@pytest.mark.usefixtures("hint")
def test_only_the_signals_archivey_knows_are_used(site: Path) -> None:
    manifest = ACE_MANIFEST.replace('[".ace"]', '[".ace", ".ark"]').replace(
        '"414345500001" }', '"414345500001" }, { offset = 0, hex = "504b0304ff" }'
    )
    install(site, OWNER, ace_package(manifest), points="ace = ace_plugin")
    _load()
    (info,) = [p for p in list_providers() if p.name == OWNER]
    assert info.status is ProviderStatus.LOADED
    assert len(info.problems) == 2
    assert "0x504b0304ff" in info.problems[0]
    assert "'.ark'" in info.problems[1]
    # A longer signature than ZIP's, which would come first among archivey's own.
    assert detect_format(io.BytesIO(b"PK\3\4\xff" + bytes(60))).format is (
        ArchiveFormat.ZIP
    )


@pytest.mark.parametrize(
    ("manifest", "reason"),
    [
        (ACE_MANIFEST.replace("1.0", "9.0"), "9.0"),
        (ACE_MANIFEST + "colour = 1\n", "colour"),
        (ACE_MANIFEST + "sequential = true\n", "not read in one pass"),
        (ACE_MANIFEST.replace('"ace"', '"ace2"').replace(".ace", ".ace2"), "--upgrade"),
    ],
)
@pytest.mark.usefixtures("hint")
def test_a_package_that_cannot_be_used_is_what_the_error_names(
    site: Path, manifest: str, reason: str
) -> None:
    manifest = manifest.replace("414345500001", "414345500002")
    install(site, OWNER, ace_package(manifest), points="ace = ace_plugin")
    _load()
    assert detect_format(io.BytesIO(DATA)).format == ACE
    with pytest.raises(PackageNotInstalledError, match="archivey-ace 1.2") as info:
        open_archive(io.BytesIO(DATA))
    component = info.value.missing[0]
    assert reason in f"{component.reason} {component.install_hint}"
    assert format_availability(ACE).missing == info.value.missing


@pytest.mark.usefixtures("hint")
def test_an_installed_package_that_was_not_loaded_says_so(
    site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(site, OWNER, ace_package(), points="ace = ace_plugin")
    monkeypatch.setattr(autoload._state, "listed", False)
    disable_autoload()
    _load()
    with pytest.raises(
        PackageNotInstalledError,
        match=r"archivey-ace 1\.\S+ is .*load_provider\('archiv",
    ) as info:
        open_archive(io.BytesIO(DATA))
    # Installing it again is no way out.
    assert [m.install_hint for m in info.value.missing] == [""]
    assert format_availability(ACE).missing == info.value.missing
    load_provider(OWNER)
    with open_archive(io.BytesIO(DATA)) as archive:
        assert archive.read("a") == b"hello"


# -- the place is the package's --------------------------------------------------------


@pytest.mark.parametrize("owner_too", [False, True])
@pytest.mark.parametrize(
    ("change", "reason", "status"),
    [
        # The caller can still choose it for the format, by its name.
        ({}, "because archivey-ace", ProviderStatus.LOADED),
        ({'"ace"': '"ace"\nsalvage = true'}, "'salvage'", ProviderStatus.REFUSED),
        ({'"ace"': '"menagerie"'}, "signature", ProviderStatus.REFUSED),
        (
            {'"ace"': '"menagerie"\nsalvage = true'},
            "signature",
            ProviderStatus.REFUSED,
        ),
    ],
)
@pytest.mark.usefixtures("hint")
def test_another_package_does_not_get_its_name_or_signature(
    site: Path,
    change: dict[str, str],
    reason: str,
    status: ProviderStatus,
    owner_too: bool,
) -> None:
    manifest = ACE_MANIFEST.replace("ace_plugin", "aaa_plugin")
    for old, new in change.items():
        manifest = manifest.replace(old, new)
    install(
        site,
        "aaa-rival",
        {"aaa_plugin/__init__.py": "", "aaa_plugin/archivey-manifest.toml": manifest},
        points="a = aaa_plugin",
    )
    if owner_too:
        install(site, OWNER, ace_package(), points="ace = ace_plugin")
    _load()
    (rival,) = [p for p in list_providers() if p.name == "aaa-rival"]
    assert (rival.status, rival.formats) == (status, ())
    assert reason in rival.problems[0]
    assert detect_format(io.BytesIO(DATA)).provider == OWNER
    if owner_too:
        with open_archive(io.BytesIO(DATA)) as archive:
            assert archive.read("a") == b"hello"
    else:
        with pytest.raises(PackageNotInstalledError, match="pip install archivey-ace"):
            open_archive(io.BytesIO(DATA))


@pytest.mark.usefixtures("hint")
def test_another_package_does_not_get_its_extension(site: Path) -> None:
    manifest = (
        ACE_MANIFEST.replace("ace_plugin", "aaa_plugin")
        .replace('"ace"', '"menagerie"')
        .replace("414345500001", "4d454e41")
    )
    install(
        site,
        "aaa-rival",
        {"aaa_plugin/__init__.py": "", "aaa_plugin/archivey-manifest.toml": manifest},
        points="a = aaa_plugin",
    )
    _load()
    (rival,) = [p for p in list_providers() if p.name == "aaa-rival"]
    assert rival.status is ProviderStatus.LOADED
    assert "'.ace'" in rival.problems[0]
    assert get_registry().extension_map()[".ace"] == ACE


@pytest.mark.usefixtures("hint")
@pytest.mark.parametrize("name", ["ace", "ACE"])
def test_a_program_does_not_get_its_name_either(name: str) -> None:
    class Handler(IndexedFormatHandler):
        format = ArchiveFormat(ContainerFormat(name))
        extensions = (".ace2",)
        magic = (Magic(0, b"ACE2"),)

    with pytest.raises(ArchiveyUsageError, match="keeps the name 'ace'"):
        register_format(Handler)


@pytest.mark.usefixtures("hint")
def test_a_program_that_claims_its_files_does_not_change_what_a_file_is() -> None:
    class Handler(IndexedFormatHandler):
        format = ArchiveFormat("menagerie")
        extensions = (".men",)
        magic = (Magic(0, ACE_MAGIC[:-1]),)

    register_format(Handler)
    assert detect_format(io.BytesIO(DATA)).format == ACE


def test_a_replaceable_one_is_read_by_the_handler_the_caller_chose(
    site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = dataclasses.replace(HINT, replaceable=True)
    monkeypatch.setattr(format_table, "HINTED_FORMATS", (entry,))
    format_table.replaceable_containers.cache_clear()
    register_hint(get_registry(), entry)
    install(site, "another-ace", ace_package(None))
    base = importlib.import_module("ace_plugin.reader").AceHandler
    handler = type("Chosen", (base,), {"extensions": (), "magic": ()})
    policy = FormatPolicy(replace={ACE.container: handler})
    try:
        with open_archive(
            io.BytesIO(DATA), config=ArchiveyConfig(formats=policy)
        ) as archive:
            assert archive.format == ACE
            assert archive.format_info.provider == OWNER
            assert archive.read("a") == b"hello"
        with pytest.raises(PackageNotInstalledError):
            open_archive(io.BytesIO(DATA))
        barred = dataclasses.replace(policy, providers=frozenset({"archivey"}))
        with pytest.raises(UnsupportedFeatureError, match=f"does not list '{OWNER}'"):
            open_archive(io.BytesIO(DATA), config=ArchiveyConfig(formats=barred))
    finally:
        monkeypatch.undo()
        format_table.replaceable_containers.cache_clear()


def test_a_hint_names_the_package_as_installed_ones_are_named(site: Path) -> None:
    with pytest.raises(AssertionError):
        register_hint(get_registry(), dataclasses.replace(HINT, handler="Archivey_Ace"))


# -- a narrower format of the same package ---------------------------------------------

ACEPKG = ArchiveFormat("acepkg")
ACEPKG_HINT = HandlerEntry(OWNER, ACEPKG, extensions=(".zpkg",), refines=((ACE, ""),))
REFINING = """
[[format]]
name = "acepkg"
extensions = [".zpkg"]
handler = "ace_plugin.pkg:PkgHandler"
refines = [{ format = "ace", check = "ace_plugin.pkg:is_package" }]
"""
PKG = """
from ace_plugin.reader import AceReader
from archivey.formats import IndexedFormatHandler
from archivey.types import ArchiveFormat


def is_package(peek, name):
    return peek(14)[6:].startswith(b"package")


class PkgHandler(IndexedFormatHandler):
    format = ArchiveFormat("acepkg")
    extensions = (".zpkg",)

    def open(self, source, context):
        return AceReader(source)
"""
PACKAGE_DATA = ACE_MAGIC + b"package"


def _install_refining(site: Path, pkg: str = PKG) -> None:
    files = ace_package(ACE_MANIFEST + REFINING, {"ace_plugin/pkg.py": pkg})
    install(site, OWNER, files, points="ace = ace_plugin")
    _load()


@pytest.fixture
def refining_hint(site: Path) -> None:
    for entry in (HINT, ACEPKG_HINT):
        register_hint(get_registry(), entry)


def _named(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


@pytest.mark.usefixtures("refining_hint")
@pytest.mark.parametrize("installed", [False, True])
def test_a_refinement_goes_by_the_name_where_its_check_cannot_run(
    site: Path, tmp_path: Path, installed: bool
) -> None:
    if installed:
        _install_refining(site)
    config = _only_archivey() if installed else None
    for name, wants in (("a.zpkg", ACEPKG), ("a.ace", ACE), ("a.bin", ACE)):
        path = _named(tmp_path, name, PACKAGE_DATA)
        assert detect_format(path, config=config).format == wants
        with pytest.raises((PackageNotInstalledError, UnsupportedFeatureError)):
            open_archive(path, config=config)
    assert "ace_plugin" not in sys.modules


@pytest.mark.parametrize("hinted", [False, True])
def test_the_package_s_check_tells_the_narrower_format(
    site: Path, tmp_path: Path, hinted: bool
) -> None:
    if hinted:
        for entry in (HINT, ACEPKG_HINT):
            register_hint(get_registry(), entry)
    _install_refining(site)
    (info,) = [p for p in list_providers() if p.name == OWNER]
    assert (info.formats, info.problems) == ((ACE, ACEPKG), ())
    assert detect_format(io.BytesIO(PACKAGE_DATA)).format == ACEPKG
    assert detect_format(io.BytesIO(DATA)).format == ACE
    with open_archive(io.BytesIO(PACKAGE_DATA)) as archive:
        assert archive.format == ACEPKG
        assert archive.read("a") == b"package"


@pytest.mark.parametrize("error", ["KeyError", "FileNotFoundError"])
def test_a_check_that_fails_says_no(
    site: Path, caplog: pytest.LogCaptureFixture, error: str
) -> None:
    _install_refining(site, PKG.replace("return peek", f"raise {error}(peek)\n    #"))
    with caplog.at_level("WARNING", logger="archivey.detection"):
        assert detect_format(io.BytesIO(PACKAGE_DATA)).format == ACE
    assert "ace_plugin.pkg:is_package" in caplog.text


@pytest.mark.parametrize(
    "call",
    [
        "peek(14, -1)",
        "peek(-1)",
        "peek('x')",
        "peek(1 << 70)",
        "peek(end=14)",
        "peek()",
        "peek(14, 0, 0)",
    ],
)
def test_a_check_with_a_bad_read_says_no(
    site: Path, caplog: pytest.LogCaptureFixture, call: str
) -> None:
    """The mistake is the check's: it is not what the source raised."""
    _install_refining(site, PKG.replace("return peek", f"return {call} or peek"))
    with caplog.at_level("WARNING", logger="archivey.detection"):
        assert detect_format(io.BytesIO(PACKAGE_DATA)).format == ACE
    assert "ace_plugin.pkg:is_package" in caplog.text


@pytest.mark.parametrize("catches", [False, True])
def test_what_the_source_raises_in_a_check_ends_the_detection(
    site: Path, caplog: pytest.LogCaptureFixture, catches: bool
) -> None:
    """It is no failure of the check, even one that catches every error."""
    read = "return peek(100_000)[6:].startswith(b'package')"
    if catches:
        read = f"try:\n        {read}\n    except Exception:\n        return False"
    _install_refining(
        site, PKG.replace('return peek(14)[6:].startswith(b"package")', read)
    )
    data = PACKAGE_DATA + bytes(200_000)
    assert detect_format(io.BytesIO(data)).format == ACEPKG
    with pytest.raises(SourceStop):
        detect_format(StoppingSource(data, 50_000))
    assert not caplog.records


def test_a_refinement_the_table_does_not_have_is_left_out(site: Path) -> None:
    register_hint(get_registry(), HINT)
    register_hint(get_registry(), dataclasses.replace(ACEPKG_HINT, refines=()))
    _install_refining(site)
    (info,) = [p for p in list_providers() if p.name == OWNER]
    assert "refinement of 'ace'" in info.problems[0]
    assert detect_format(io.BytesIO(PACKAGE_DATA)).format == ACE


# -- a longer signature of archivey's own table -----------------------------------------


@pytest.mark.parametrize("wrap", [bytes, gzip.compress])
@pytest.mark.parametrize(
    ("data", "name"),
    [
        (
            b"!<arch>\ndebian-binary   1700000000  0     0     100644  4         `\n",
            "deb",
        ),
        (
            b"!<arch>\nhello.o/        1700000000  0     0     100644  4         `\n",
            "ar",
        ),
    ],
)
def test_a_longer_signature_wins_inside_a_stream_too(
    data: bytes, name: str, wrap: Callable[[bytes], bytes]
) -> None:
    """Whatever the table's order, and with or without the package."""
    found = detect_format(io.BytesIO(wrap(data + b"2.0\n"))).format
    assert found.container == ContainerFormat(name)
