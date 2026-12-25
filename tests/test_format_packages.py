"""The formats that left archivey for the packages under ``packages/``: what archivey
keeps of them (the hint table and the deprecated constants), and what ties each package
to the archivey it is released with."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import io
import os
import re
import subprocess
import sys
import tomllib
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyUsageError,
    ContainerFormat,
    FormatPolicy,
    StreamFormat,
    detect_format,
    format_availability,
)
from archivey.internal.format_table import (
    CORE_CODECS,
    HINTED_FORMATS,
    HandlerEntry,
    packaged_methods,
)
from archivey.internal.manifest import read_manifest
from archivey.types import CompressionAlgorithm
from tests.conftest import has_package
from tests.rpm_builder import RpmFile, RpmPackage, build_rpm

REPO_ROOT = Path(__file__).resolve().parents[1]
RPM = ArchiveFormat("rpm")
MAKESELF = ArchiveFormat("makeself")
XAR = ArchiveFormat("xar")
PKG = ArchiveFormat("pkg")
CAB = ArchiveFormat("cab")
ISO = ArchiveFormat("iso")
SQUASHFS = ArchiveFormat("squashfs")
DMG = ArchiveFormat("dmg")
PBZX = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("pbzx"))
DOT_Z = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("Z"))


def _project(path: Path) -> dict[str, Any]:
    return tomllib.loads((path / "pyproject.toml").read_text(encoding="utf-8"))


ROOT = _project(REPO_ROOT)["project"]
PACKAGES = {
    path.parent.parent.name: path.parent.parent
    for path in sorted(REPO_ROOT.glob("packages/*/src/*"))
    if (path / "archivey-manifest.toml").exists()
}
each_package = pytest.mark.parametrize("name", PACKAGES)


def _module(name: str) -> str:
    return name.replace("-", "_")


# -- the hint table --------------------------------------------------------------------


@each_package
def test_the_hint_table_says_what_the_manifest_says(name: str) -> None:
    """archivey recognises the format from its own copy where the package is missing, so
    the copy has to be right. ``speedup_codecs`` and ``optional_codecs`` are
    archivey's alone, and so are ``probe``, a check of its own that stands in for a
    signature, the search behind a stub, which archivey runs itself, what it says of
    a replacement reader, a trailer, and the methods it decodes itself."""
    module = _module(name)
    path = PACKAGES[name] / "src" / module / "archivey-manifest.toml"
    manifest = read_manifest(path.read_bytes(), package=module)
    assert manifest.compatible
    hinted = [
        dataclasses.replace(
            hint,
            handler="",
            probe=None,
            speedup_codecs=(),
            optional_codecs=(),
            behind_stub=False,
            stub_validator=None,
            stub_parser_scans=False,
            replaceable=False,
            refused_for_replacement=None,
            trailers=(),
            also_decodes=(),
            methods=(),
        )
        for hint in HINTED_FORMATS
        if hint.handler == name
    ]
    assert hinted == [_without_code(entry) for entry in manifest.formats]


def _without_code(entry: HandlerEntry) -> HandlerEntry:
    """The entry without the paths of the package's code. archivey's copy has none: a
    format that refines another goes by its extensions there."""
    refines = tuple((base, "") for base, _ in entry.refines)
    return dataclasses.replace(entry, handler="", refines=refines)


@each_package
def test_the_codec_table_says_what_the_manifest_says(name: str) -> None:
    """The same for the compressed file types a package decodes. ``codec``, ``method``
    and ``also_decodes`` are archivey's alone."""
    module = _module(name)
    path = PACKAGES[name] / "src" / module / "archivey-manifest.toml"
    manifest = read_manifest(path.read_bytes(), package=module)
    hinted = [
        (row.stream, row.extensions, row.magic)
        for row in CORE_CODECS
        if row.package == name and row.stream is not None
    ]
    declared = [
        (codec.name, codec.extensions, codec.magic)
        for codec in manifest.codecs
        if isinstance(codec.name, StreamFormat)
    ]
    assert hinted == declared


@each_package
def test_the_codec_table_has_each_method_of_the_manifest(name: str) -> None:
    """A method with no file of its own to find: its row and its table say only whose
    it is."""
    module = _module(name)
    path = PACKAGES[name] / "src" / module / "archivey-manifest.toml"
    manifest = read_manifest(path.read_bytes(), package=module)
    hinted = [
        row.method for row in CORE_CODECS if row.package == name and row.stream is None
    ]
    assert hinted == [
        codec.name
        for codec in manifest.codecs
        if isinstance(codec.name, CompressionAlgorithm)
    ]


def test_every_hinted_format_has_a_package_here() -> None:
    hinted = {hint.handler for hint in HINTED_FORMATS}
    assert hinted | {row.package for row in CORE_CODECS if row.package} == set(PACKAGES)


def test_archiveys_source_names_a_moved_format_in_one_place() -> None:
    """The format table is that place, with the deprecated constants and the ``Codec``
    keys of its codec rows (``base.py``), and what archivey knows of a codec beyond its
    row (``codec_hints.py``, and ``format_adapter.py`` for Brotli, which a reader may
    ask to decode as one stream). ``core.py`` knows that an ARJ or a CAB can be a
    set of volumes, ``volumes.py`` how an ARJ set is named, and ``salvage_segments.py``
    that damage in a Brotli stream shifts what follows, which no package can say yet.
    Any other (a list of containers, a check on a name) would be a rule no other plugin
    gets."""
    names = {hint.format.container.value for hint in HINTED_FORMATS}
    names |= {row.stream.value for row in CORE_CODECS if row.package and row.stream}
    # A letter says too little to look for: volumes.py has it of a split ZIP's .Z01. LZ4
    # and LZO are compression methods too, which archivey's own formats use.
    names -= {"Z", "lz4", "lzo"}
    # Its "ar" is Arabic.
    languages = "_name_encoding_tables.py"
    found = []
    for path in sorted((REPO_ROOT / "src" / "archivey").rglob("*.py")):
        if path.name == languages:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Constant) and node.value in names) or (
                isinstance(node, ast.Attribute)
                and node.attr in {name.upper() for name in names}
            ):
                found.append(path.name)
    assert sorted(set(found)) == [
        "base.py",
        "codec_hints.py",
        "core.py",
        "format_adapter.py",
        "format_table.py",
        "salvage_segments.py",
        "types.py",
        "volumes.py",
    ]


# -- an archivey without the package ---------------------------------------------------


def _rpm() -> bytes:
    return build_rpm(RpmPackage([RpmFile(b"/opt/a", data=b"data")]))


def test_an_rpm_without_the_package_is_refused_by_name(tmp_path: Path) -> None:
    """In a process that loads no installed package, so also where the package is
    installed. Where it is not, the message says how to install it."""
    path = tmp_path / "a.bin"
    path.write_bytes(_rpm())
    script = (
        "import sys, archivey\n"
        "try:\n"
        "    archivey.open_archive(sys.argv[1])\n"
        "except archivey.PackageNotInstalledError as exc:\n"
        "    print(exc)\n"
    )
    printed = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        env={**os.environ, "ARCHIVEY_PLUGIN_AUTOLOAD": "0"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    advice = (
        "load_provider('archivey-package-formats')"
        if has_package("archivey_package_formats")
        else "pip install archivey-package-formats"
    )
    assert advice in printed


# -- the deprecated constants ----------------------------------------------------------


@pytest.mark.parametrize(
    ("read", "value", "instead"),
    [
        (
            lambda: ArchiveFormat.RPM,
            RPM,
            "archivey_package_formats.RPM",
        ),
        (
            lambda: ContainerFormat.RPM,
            ContainerFormat("rpm"),
            'ContainerFormat("rpm")',
        ),
        (lambda: ArchiveFormat.MAKESELF, MAKESELF, "archivey_package_formats.MAKESELF"),
        (
            lambda: ContainerFormat.MAKESELF,
            MAKESELF.container,
            'ContainerFormat("makeself")',
        ),
        (lambda: ArchiveFormat.XAR, XAR, "archivey_package_formats.XAR"),
        (lambda: ContainerFormat.XAR, XAR.container, 'ContainerFormat("xar")'),
        (lambda: ArchiveFormat.PKG, PKG, "archivey_package_formats.PKG"),
        (lambda: ContainerFormat.PKG, PKG.container, 'ContainerFormat("pkg")'),
        (lambda: ArchiveFormat.CAB, CAB, "archivey_package_formats.CAB"),
        (lambda: ContainerFormat.CAB, CAB.container, 'ContainerFormat("cab")'),
        (lambda: ArchiveFormat.PBZX, PBZX, "archivey_package_formats.PBZX"),
        (lambda: StreamFormat.PBZX, PBZX.stream, 'StreamFormat("pbzx")'),
        (lambda: ArchiveFormat.Z, DOT_Z, "archivey_legacy_formats.Z"),
        (lambda: ArchiveFormat.ISO, ISO, "archivey_disk_images.ISO"),
        (lambda: ContainerFormat.ISO, ISO.container, 'ContainerFormat("iso")'),
        (lambda: ArchiveFormat.SQUASHFS, SQUASHFS, "archivey_disk_images.SQUASHFS"),
        (
            lambda: ContainerFormat.SQUASHFS,
            SQUASHFS.container,
            'ContainerFormat("squashfs")',
        ),
        (lambda: ArchiveFormat.DMG, DMG, "archivey_dmg.DMG"),
        (lambda: ContainerFormat.DMG, DMG.container, 'ContainerFormat("dmg")'),
        (lambda: StreamFormat.UNIX_COMPRESS, DOT_Z.stream, 'StreamFormat("Z")'),
    ],
)
def test_a_moved_constant_works_and_warns(
    read: Callable[[], object], value: object, instead: str
) -> None:
    with pytest.warns(DeprecationWarning, match=re.escape(instead)) as caught:
        assert read() == value
    [warning] = caught
    if value in (DOT_Z, DOT_Z.stream):
        package = "archivey-legacy-formats"
    elif value in (ISO, ISO.container, SQUASHFS, SQUASHFS.container):
        package = "archivey-disk-images"
    elif value in (DMG, DMG.container):
        package = "archivey-dmg"
    else:
        package = "archivey-package-formats"
    assert package in str(warning.message)
    assert warning.filename == __file__


def _moved_methods() -> dict[str, CompressionAlgorithm]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        constants = dict(CompressionAlgorithm.__members__)
    return {
        name: method
        for name, method in constants.items()
        if method in _PACKAGED_METHODS
    }


_PACKAGED_METHODS = packaged_methods()


def _packages_of_methods() -> dict[CompressionAlgorithm, set[str]]:
    """The package that decodes each method, from the format table."""
    packages: dict[CompressionAlgorithm, set[str]] = {}
    for codec in CORE_CODECS:
        if codec.package and codec.method in _PACKAGED_METHODS:
            packages.setdefault(codec.method, set()).add(codec.package)
    for entry in HINTED_FORMATS:
        for method in entry.methods:
            packages.setdefault(method, set()).add(str(entry.handler))
    return packages


def test_a_moved_method_works_and_warns() -> None:
    """The methods only a package decodes: their constants warn, and name the package."""
    moved = _moved_methods()
    assert set(moved.values()) == _PACKAGED_METHODS
    packages = _packages_of_methods()
    for constant, method in moved.items():
        with pytest.warns(DeprecationWarning) as caught:
            assert getattr(CompressionAlgorithm, constant) == method
        [warning] = caught
        assert f'Use CompressionAlgorithm("{method.value}")' in str(warning.message)
        package = re.search(r"package (archivey-[a-z-]+)", str(warning.message))
        assert package is not None and {package[1]} == packages[method]
        assert warning.filename == __file__


def test_the_class_names_the_package_of_each_method() -> None:
    doc = inspect.getdoc(CompressionAlgorithm) or ""
    listed = {
        CompressionAlgorithm(name): {package}
        for names, package in re.findall(r"([^()]*)\(``(archivey-[a-z-]+)``\)", doc)
        for name in re.findall(r'``"([a-z0-9_]+)"``', names)
    }
    assert listed == _packages_of_methods()


@pytest.mark.parametrize("method", sorted(m.value for m in _PACKAGED_METHODS))
def test_a_packages_method_can_be_turned_off_on_every_install(method: str) -> None:
    """``exclude=`` takes the name whether its package is there or not, so a policy
    reads the same everywhere, and a misspelt one still says what was meant."""
    listed = CompressionAlgorithm(method)
    policy = FormatPolicy(exclude={listed})
    assert policy.allows(ArchiveFormat.ZIP)
    assert policy._codec_refusal(listed) is not None
    with pytest.raises(ArchiveyUsageError, match=f"did you mean.*'{method}'"):
        FormatPolicy(exclude={CompressionAlgorithm(method.upper())}).allows(
            ArchiveFormat.ZIP
        )


def test_a_moved_name_is_a_plugins_name() -> None:
    """Without a warning: only the constant is deprecated, not the name."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert repr(ContainerFormat("rpm")) == "ContainerFormat('rpm')"
        assert RPM.display_name == "RPM"
        assert RPM.file_extension() == "rpm"
        assert detect_format(io.BytesIO(_rpm())).format == RPM
        assert format_availability("rpm").format == RPM


# -- the packages' metadata ------------------------------------------------------------


@each_package
def test_a_package_is_released_with_archivey(name: str) -> None:
    """One version, and each asks for the other's minor: ``~=0.7.2`` is 0.7.2 or a later
    0.7."""
    project = _project(PACKAGES[name])["project"]
    version = ROOT["version"]
    assert project["name"] == name
    assert project["version"] == version
    assert project["dependencies"] == [f"archivey~={version}"]
    assert project["requires-python"] == ROOT["requires-python"]
    for extra in ("recommended", "free-threaded"):
        assert f"{name}~={version}" in ROOT["optional-dependencies"][extra]
    assert (PACKAGES[name] / "LICENSE").read_bytes() == (
        REPO_ROOT / "LICENSE"
    ).read_bytes()


@each_package
def test_a_package_is_found_by_its_entry_point(name: str) -> None:
    points = _project(PACKAGES[name])["project"]["entry-points"]
    assert list(points) == ["archivey.plugins"]
    assert list(points["archivey.plugins"].values()) == [_module(name)]


@each_package
def test_the_tools_check_a_package_as_they_check_archivey(name: str) -> None:
    """The type checkers and the test run name each package's folder."""
    tool = _project(REPO_ROOT)["tool"]
    source = f"packages/{name}/src"
    assert source in tool["pyrefly"]["project-includes"]
    assert source in tool["pyrefly"]["search-path"]
    assert source in tool["ty"]["src"]["include"]
    assert source in tool["ty"]["environment"]["root"]
    assert f"packages/{name}/tests" in tool["pytest"]["ini_options"]["testpaths"]
    assert f"packages/{name}" in tool["uv"]["workspace"]["members"]


@each_package
def test_the_publish_workflow_builds_and_uploads_a_package(name: str) -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(
        encoding="utf-8"
    )
    assert f"uv build packages/{name} --out-dir dist/{name}" in workflow
    assert workflow.count(f"packages-dir: dist/{name}/") == 2
