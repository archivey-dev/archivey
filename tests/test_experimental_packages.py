"""Two installed packages with a reader for one format: which one reads by default, and
how a call chooses the other (``experimental`` in a manifest,
``FormatPolicy(replace=)`` with a package's name, ``archivey --reader``)."""

from __future__ import annotations

import gzip
import io
import sys
import tarfile
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    FormatPolicy,
    PackageNotInstalledError,
    detect_format,
    format_availability,
    open_archive,
    open_pipe,
)
from archivey.cli.main import main
from archivey.core import list_known_libraries, list_supported_formats
from archivey.exceptions import (
    ArchiveyUsageError,
    PluginError,
    UnsupportedFeatureError,
)
from archivey.formats import ProviderStatus, list_providers, load_provider
from archivey.internal import autoload, discovery
from archivey.internal.format_adapter import registration_scope
from archivey.internal.registry import get_registry
from archivey.types import ContainerFormat, FormatSupport, StreamFormat
from tests.plugin_packages import ACE_MAGIC, ACE_MANIFEST, ace_package, install
from tests.streams_util import NonSeekableBytesIO

ACE = ArchiveFormat("ace")
DATA = ACE_MAGIC + b"hello"
STABLE = "archivey-zzz"
"""Last by name, so that only the ``experimental`` line puts another after it."""
TRIAL = "archivey-aaa-experimental"

EXPERIMENTAL = ACE_MANIFEST.replace('api = "1.0"', 'api = "1.3"\nexperimental = true')


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "site"
    path.mkdir()
    monkeypatch.syspath_prepend(str(path))
    monkeypatch.delenv(autoload.SWITCH, raising=False)
    exposing = discovery._exposing
    exposing.cache_clear()
    before = set(sys.modules)
    with registration_scope():
        autoload._state.packages.clear()
        yield path
    exposing.cache_clear()
    for name in set(sys.modules) - before:
        if name.startswith(("archivey_zzz", "archivey_aaa")):
            del sys.modules[name]


def _load() -> None:
    autoload.register_installed(get_registry())


def _package(site: Path, dist: str, manifest: str, reader: str | None = None) -> None:
    """The ace package as the distribution ``dist``, under a module name of its own. The
    one member it lists has the name of ``dist``."""
    module = dist.replace("-", "_")
    files = ace_package(manifest)
    if reader is not None:
        files["ace_plugin/reader.py"] = reader
    install(
        site,
        dist,
        {
            name.replace("ace_plugin", module): text.replace(
                "ace_plugin", module
            ).replace('name="a"', f'name="{dist}"')
            for name, text in files.items()
        },
        points=f"ace = {module}",
    )


def _both(site: Path) -> None:
    _package(site, STABLE, ACE_MANIFEST)
    _package(site, TRIAL, EXPERIMENTAL)
    _load()


def _config(**policy: object) -> ArchiveyConfig:
    return ArchiveyConfig(formats=FormatPolicy(**policy))  # type: ignore[arg-type]


def _names(data: bytes, config: ArchiveyConfig | None = None) -> list[str]:
    with open_archive(io.BytesIO(data), config=config) as reader:
        names = [m.name for m in reader]
        assert [reader.read(m) for m in reader.members() if m.is_file]
        return names


def _provider(name: str) -> tuple[ProviderStatus, tuple[ArchiveFormat, ...], str]:
    (info,) = [p for p in list_providers() if p.name == name]
    return info.status, info.formats, " ".join(info.problems)


# -- the default ----------------------------------------------------------------------


def test_an_experimental_package_takes_no_format_from_another(site: Path) -> None:
    _both(site)
    assert _names(DATA) == [STABLE]
    assert detect_format(io.BytesIO(DATA)).provider == STABLE
    assert _provider(STABLE) == (ProviderStatus.LOADED, (ACE,), "")
    status, formats, problems = _provider(TRIAL)
    assert (status, formats) == (ProviderStatus.LOADED, ())
    assert f"replace={{ContainerFormat('ace'): '{TRIAL}'}}" in problems
    # A package that could not be used would be pointed at when nothing reads a file.
    assert not {STABLE, TRIAL} & set(autoload.with_problems())
    assert [p.name for p in list_providers()] == sorted(
        p.name for p in list_providers()
    )


def test_an_experimental_package_alone_reads_its_format(site: Path) -> None:
    _package(site, TRIAL, EXPERIMENTAL)
    _load()
    assert _names(DATA) == [TRIAL]
    assert _names(DATA, _config(replace={ContainerFormat("ace"): TRIAL})) == [TRIAL]


def test_an_experimental_package_leaves_a_signature_to_the_other(site: Path) -> None:
    """Also when the two give the format different names."""
    _package(site, STABLE, ACE_MANIFEST)
    _package(site, TRIAL, EXPERIMENTAL.replace('"ace"', '"ace2"'))
    _load()
    assert detect_format(io.BytesIO(DATA)).format == ACE
    assert "signature" in _provider(TRIAL)[2]


def test_the_package_that_is_no_default_may_be_a_stable_one(site: Path) -> None:
    _package(site, "archivey-aaa", ACE_MANIFEST)
    _package(site, STABLE, ACE_MANIFEST)
    _load()
    assert _names(DATA) == ["archivey-aaa"]
    assert _names(DATA, _config(replace={ContainerFormat("ace"): STABLE})) == [STABLE]


# -- the choice -----------------------------------------------------------------------


def test_a_call_chooses_the_experimental_reader(site: Path) -> None:
    _both(site)
    config = _config(replace={ContainerFormat("ace"): "Archivey_AAA.experimental"})
    assert _names(DATA, config) == [TRIAL]
    assert _names(DATA) == [STABLE]  # one call only
    assert format_availability("ace", config=config).support is FormatSupport.FULL
    with open_archive(io.BytesIO(DATA), config=config, format="ace") as reader:
        assert reader.format == ACE
        assert [m.name for m in reader] == [TRIAL]
    # The package that reads it anyway may be named.
    assert _names(DATA, _config(replace={ContainerFormat("ace"): STABLE})) == [STABLE]


def test_the_policy_with_a_package_is_a_value(site: Path) -> None:
    one, other = (
        FormatPolicy(replace={k: TRIAL})
        for k in (ContainerFormat("ace"), ACE.container)
    )
    assert one == other
    assert hash(one) == hash(other)
    assert dict(one.replace) == {ContainerFormat("ace"): TRIAL}


def test_the_default_s_provider_has_to_be_allowed(site: Path) -> None:
    """Finding the file can run its code, and so can reading it with the chosen one."""
    _both(site)
    chosen = {ContainerFormat("ace"): TRIAL}
    config = _config(replace=chosen, providers={"archivey", STABLE, TRIAL})
    assert _names(DATA, config) == [TRIAL]
    config = _config(replace=chosen, providers={"archivey", TRIAL})
    with pytest.raises(UnsupportedFeatureError, match=f"does not list '{STABLE}'"):
        open_archive(io.BytesIO(DATA), config=config, format="ace")
    for allowed in ({"archivey"}, {"archivey", STABLE}):
        with pytest.raises(ArchiveyUsageError, match=f"replace= names '{TRIAL}'"):
            FormatPolicy(replace=chosen, providers=allowed)


def test_a_package_that_cannot_read_the_format_says_why(site: Path) -> None:
    _both(site)
    absent = _config(replace={ContainerFormat("ace"): "archivey-absent"})
    with pytest.raises(PackageNotInstalledError, match="pip install archivey-absent"):
        open_archive(io.BytesIO(DATA), config=absent)
    answer = format_availability("ace", config=absent)
    assert answer.support is FormatSupport.NONE
    assert [m.name for m in answer.missing] == ["archivey-absent"]
    with pytest.raises(PackageNotInstalledError, match="has no format 'zip'"):
        open_archive(_zip(), config=_config(replace={ContainerFormat.ZIP: TRIAL}))
    # Said at once for a pipe too, and not that the archive should be copied first.
    for opens in (open_archive, open_pipe):
        with pytest.raises(PackageNotInstalledError, match="archivey-absent"):
            opens(
                NonSeekableBytesIO(_zip().getvalue()),
                config=_config(replace={ContainerFormat.ZIP: "archivey-absent"}),
            )
    # Nothing is wrong for a file of another format.
    assert _names(_zip().getvalue(), absent) == ["z"]


def test_a_library_the_chosen_reader_needs(site: Path) -> None:
    _package(site, STABLE, ACE_MANIFEST)
    _package(site, TRIAL, EXPERIMENTAL + 'requires = ["no_such_module"]\n')
    _load()
    assert _names(DATA) == [STABLE]
    assert "no_such_module" in map(str, list_known_libraries())
    with pytest.raises(PackageNotInstalledError, match="no_such_module"):
        open_archive(
            io.BytesIO(DATA), config=_config(replace={ContainerFormat("ace"): TRIAL})
        )


@pytest.mark.parametrize(
    ("replace", "match"),
    [
        ({ContainerFormat("ace"): "no name!"}, "not a distribution name"),
        ({"zip": TRIAL}, "ContainerFormat members as the keys"),
        ({StreamFormat.GZIP: TRIAL}, "ContainerFormat members as the keys"),
        ({ContainerFormat.DIRECTORY: TRIAL}, "no archive format"),
        ({ContainerFormat("iso"): "archivey"}, "does not read"),
        ({3: TRIAL}, "ContainerFormat members as the keys"),
        ({ContainerFormat("ace"): 3}, "with a handler class"),
        ({ContainerFormat.ZIP: 3}, "or the name of an installed package"),
    ],
)
def test_what_replace_does_not_take(replace: Any, match: str) -> None:
    with pytest.raises(ArchiveyUsageError, match=match):
        FormatPolicy(replace=replace)


@pytest.mark.parametrize(
    ("name", "match"), [("acee", "no container"), ("gz", "is a compression")]
)
def test_a_name_no_container_has_is_refused_when_a_call_starts(
    site: Path, name: str, match: str
) -> None:
    _both(site)
    with pytest.raises(ArchiveyUsageError, match=match):
        open_archive(_zip(), config=_config(replace={ContainerFormat(name): TRIAL}))


# -- archivey's own formats ------------------------------------------------------------


def _zip() -> io.BytesIO:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("z", b"zipped")
    data.seek(0)
    return data


def test_a_package_reads_archivey_s_own_format_when_named(site: Path) -> None:
    """Its member's data is what the toy reader makes of the bytes."""
    _package(
        site,
        TRIAL,
        EXPERIMENTAL.replace('"ace"', '"zip"', 1),
        ace_package()["ace_plugin/reader.py"]
        .replace('ArchiveFormat("ace")', "ArchiveFormat.ZIP")
        .replace('    extensions = (".ace",)\n', "")
        .replace('    magic = (Magic(0, b"ACEP\\0\\1"),)\n', ""),
    )
    _load()
    data = _zip().getvalue()
    assert _names(data) == ["z"]
    assert _names(data, _config(replace={ContainerFormat.ZIP: TRIAL})) == [TRIAL]
    assert _names(data, _config(replace={ContainerFormat.ZIP: "archivey"})) == ["z"]


TAR_READER = """
from archivey.formats import MemberSpan, SequentialFormatHandler, SequentialReader
from archivey.types import ArchiveFormat, ArchiveMember, MemberType


class TarReader(SequentialReader):
    def walk(self, stream):
        while (header := stream.read(512)).strip(b"\\0"):
            size = int(header[124:135], 8)
            name = header[:100].rstrip(b"\\0").decode() + "-by-the-package"
            member = ArchiveMember(type=MemberType.FILE, name=name, size=size)
            yield MemberSpan(member, size)
            stream.skip(-size % 512)


class AceHandler(SequentialFormatHandler):
    format = ArchiveFormat.TAR

    def open_sequential(self, context):
        return TarReader()
"""
TAR_MANIFEST = """
api = "1.3"
experimental = true

[[format]]
name = "tar"
sequential = true
handler = "ace_plugin.reader:AceHandler"
"""


def _tar() -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name in ("one", "two"):
            info = tarfile.TarInfo(name)
            info.size = 5
            archive.addfile(info, io.BytesIO(name.encode() + b"!!"))
    return data.getvalue()


@pytest.mark.parametrize("compressed", [False, True])
def test_a_package_reads_tar_when_named(site: Path, compressed: bool) -> None:
    _package(site, TRIAL, TAR_MANIFEST, TAR_READER)
    _load()
    data = gzip.compress(_tar()) if compressed else _tar()
    config = _config(replace={ContainerFormat.TAR: TRIAL})
    expected = {"one-by-the-package": b"one!!", "two-by-the-package": b"two!!"}
    assert _names(data) == ["one", "two"]
    with open_archive(io.BytesIO(data), config=config) as reader:
        assert {m.name: reader.read(m) for m in reader.members()} == expected
    with open_pipe(NonSeekableBytesIO(data), config=config) as pipe:
        assert {
            m.name: s.read() for m, s in pipe.stream_members() if s is not None
        } == expected


def test_naming_a_package_adds_no_compressed_pair(site: Path) -> None:
    """Only a format read in one pass is read inside a compressed file."""
    _both(site)
    config = _config(replace={ContainerFormat("ace"): TRIAL})
    pair = ArchiveFormat(ContainerFormat("ace"), StreamFormat.GZIP)
    assert format_availability(pair).support is FormatSupport.NONE
    assert format_availability(pair, config=config).support is FormatSupport.NONE
    assert pair not in list_supported_formats(config=config)
    for data in (DATA, gzip.compress(DATA)):
        with pytest.raises(UnsupportedFeatureError):
            open_archive(io.BytesIO(data), format=pair, config=config)
    assert _names(DATA, config) == [TRIAL]


def test_a_format_read_in_one_pass_stays_one(site: Path) -> None:
    _package(site, TRIAL, TAR_MANIFEST.replace("sequential = true\n", ""), TAR_READER)
    _load()
    status, _, problems = _provider(TRIAL)
    assert status is ProviderStatus.REFUSED
    assert "read in one pass" in problems


def test_a_package_reads_a_format_another_package_is_kept_for(site: Path) -> None:
    """Without the package archivey names for the format, naming one still reads it, and
    nothing else changes."""
    _package(
        site,
        TRIAL,
        EXPERIMENTAL.replace('"ace"', '"iso"', 1),
        ace_package()["ace_plugin/reader.py"].replace('"ace"', '"iso"'),
    )
    _load()
    data = DATA
    config = _config(replace={ContainerFormat("iso"): TRIAL})
    with open_archive(io.BytesIO(data), config=config, format="iso") as reader:
        assert [m.name for m in reader] == [TRIAL]
    assert detect_format(io.BytesIO(_zip().getvalue())).format == ArchiveFormat.ZIP


def test_a_chosen_handler_that_is_not_what_its_manifest_says(site: Path) -> None:
    _package(site, STABLE, ACE_MANIFEST)
    _package(
        site,
        TRIAL,
        EXPERIMENTAL,
        ace_package()["ace_plugin/reader.py"] + "    supports_password = True\n",
    )
    _load()
    with pytest.raises((PackageNotInstalledError, PluginError), match="password"):
        open_archive(
            io.BytesIO(DATA), config=_config(replace={ContainerFormat("ace"): TRIAL})
        )


# -- packages loaded one by one, and the command line -----------------------------------


def test_packages_loaded_by_name_keep_their_order(
    site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _package(site, STABLE, ACE_MANIFEST)
    _package(site, TRIAL, EXPERIMENTAL)
    monkeypatch.setenv(autoload.SWITCH, "0")
    monkeypatch.setattr(autoload._state, "listed", False)
    _load()
    config = _config(replace={ContainerFormat("ace"): TRIAL})
    load_provider(STABLE)
    with pytest.raises(PackageNotInstalledError, match="load_provider"):
        open_archive(io.BytesIO(DATA), config=config)
    load_provider(TRIAL)
    assert _names(DATA) == [STABLE]
    assert _names(DATA, config) == [TRIAL]


def test_the_command_line_chooses_a_reader(
    site: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _both(site)
    path = tmp_path / "x.ace"
    path.write_bytes(DATA)
    choice = f"ace={TRIAL}"
    for argv, name in (
        (["list", str(path)], STABLE),
        (["list", str(path), "--reader", choice], TRIAL),
        (["--reader", choice, "list", str(path)], TRIAL),
        (["--reader", f"ACE={TRIAL}", "list", str(path)], TRIAL),
        (["--reader", choice, "list", str(path), "--reader", "zip=archivey"], TRIAL),
        (["--reader", choice, "list", str(path), "--reader", f"ace={STABLE}"], STABLE),
    ):
        assert main(argv) == 0
        assert name in capsys.readouterr().out


def test_the_last_reader_for_a_format_counts_in_any_spelling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "x.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("inside", b"")
    readers = ["--reader", "zip=archivey-absent", "--reader", "ZIP=archivey"]
    assert main(["list", str(path), *readers]) == 0
    assert "inside" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("ace", "is not FORMAT=PACKAGE"),
        ("acee=x", "no container archivey has"),
        ("ace=a b", "'a b' is not a package name"),
        ("tar+gz=x", "--reader: got 'tar+gz', which is not a well-formed name"),
        ("uncompressed=x", "--reader: uncompressed is not an archive format"),
        ("tar.gz=x", "tar.gz is two formats in one; give the archive's own, tar"),
        ("TAR.GZ=x", "TAR.GZ is two formats in one; give the archive's own, tar"),
        ("zip.nope=x", "no container archivey has"),
        ("tar.=x", "no container archivey has"),
        ("gz=x", "--reader: gz is a type of compressed file"),
        ("directory=x", "--reader: cannot replace ContainerFormat.DIRECTORY"),
    ],
)
def test_a_reader_option_that_names_nothing(
    site: Path, value: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _both(site)
    assert main(["list", "missing.ace", "--reader", value]) == 2
    err = capsys.readouterr().err
    assert message in err
    assert "Traceback" not in err


def test_the_version_report_says_how_to_choose(
    site: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _both(site)
    assert main(["--version", "-v"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert f"{TRIAL} 1.2: the default for no format" in out
