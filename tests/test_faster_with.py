"""``FormatAvailability.faster_with``: absent packages that only make a read faster."""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    PackageNotInstalledError,
    format_availability,
    open_archive,
)
from archivey.core import list_known_formats
from archivey.format_policy import FormatPolicy
from archivey.internal.excluded_libraries import EXCLUDED_REASON
from archivey.internal.kernels._select import MIN_REVISIONS
from archivey.internal.open_names import core_names
from archivey.internal.streams.codecs import deps, speedups
from archivey.internal.streams.codecs.deps import LazyOptional
from archivey.types import FormatSupport, OptionalLibrary
from tests import moved_formats
from tests.conftest import has_package, requires


def _absent(monkeypatch: pytest.MonkeyPatch, *names: OptionalLibrary) -> None:
    """Make each package in ``names`` read as not installed."""
    for name in names:
        absent = LazyOptional(name, present=False)
        if name is OptionalLibrary.RAPIDGZIP:
            monkeypatch.setattr(deps, "rapidgzip", absent)
        if name is OptionalLibrary.COMPRESS_UTILS:
            monkeypatch.setattr(deps, "compress_utils", absent)
        if name is OptionalLibrary.ARCHIVEY_SPEEDUPS:
            monkeypatch.setattr(deps, "archivey_speedups", absent)
        if name in deps.snappy_libraries:
            monkeypatch.setitem(deps.snappy_libraries, name, absent)


def _names(fmt: ArchiveFormat, config: ArchiveyConfig | None = None) -> list[str]:
    return [str(m.name) for m in format_availability(fmt, config=config).faster_with]


def test_absent_rapidgzip_slows_the_deflate_family_and_bzip2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _absent(monkeypatch, OptionalLibrary.RAPIDGZIP)
    for fmt in (
        ArchiveFormat.GZ,
        ArchiveFormat.ZLIB,
        ArchiveFormat.BZ2,
        ArchiveFormat.TAR_GZ,
        ArchiveFormat.ZIP,
        ArchiveFormat.SEVEN_Z,
    ):
        assert _names(fmt) == ["rapidgzip"], fmt
        # A speed-up never lowers the support level.
        assert format_availability(fmt).support is not FormatSupport.NONE
    assert _names(ArchiveFormat.XZ) == []
    assert _names(ArchiveFormat.TAR) == []


@requires("archivey_package_formats")
def test_payload_and_member_containers_report_rapidgzip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """XAR and PKG members and PKG, RPM, DEB and makeself payloads reach the gzip and bzip2
    codecs, so they gain from rapidgzip too; makeself's lzop payload from
    archivey-speedups."""
    _absent(
        monkeypatch,
        OptionalLibrary.RAPIDGZIP,
        OptionalLibrary.ARCHIVEY_SPEEDUPS,
        OptionalLibrary.COMPRESS_UTILS,
    )
    monkeypatch.setattr(speedups, "_speedups_install", lambda: True)
    for name in ("deb", "rpm", "xar", "pkg"):
        assert _names(ArchiveFormat(name)) == ["rapidgzip"], name
    assert _names(ArchiveFormat("makeself")) == ["rapidgzip", "archivey_speedups"]


@pytest.mark.parametrize(
    "config",
    [
        ArchiveyConfig(use_rapidgzip="off"),
        ArchiveyConfig(process_isolation="none"),
    ],
    ids=["accelerators-off", "isolation-none"],
)
def test_config_that_never_uses_rapidgzip_does_not_list_it(
    monkeypatch: pytest.MonkeyPatch, config: ArchiveyConfig
) -> None:
    _absent(monkeypatch, OptionalLibrary.RAPIDGZIP)
    for fmt in (ArchiveFormat.GZ, ArchiveFormat.BZ2, ArchiveFormat.ZIP):
        assert _names(fmt, config) == [], fmt
    assert _names(ArchiveFormat.GZ) == ["rapidgzip"]


def test_use_rapidgzip_off_drops_it_for_bzip2_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _absent(monkeypatch, OptionalLibrary.RAPIDGZIP)
    config = ArchiveyConfig(use_rapidgzip="off")
    assert _names(ArchiveFormat.GZ, config) == []
    assert _names(ArchiveFormat.BZ2, config) == []


_LZO_AND_SNAPPY = (
    OptionalLibrary.ARCHIVEY_SPEEDUPS,
    OptionalLibrary.COMPRESS_UTILS,
    OptionalLibrary.GOOGLE_CRC32C,
    OptionalLibrary.CRC32C,
)


@requires("archivey_compressors")
def test_lzo_and_snappy_report_archivey_speedups_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It does both of Snappy's jobs, so it is listed once."""
    _absent(monkeypatch, *_LZO_AND_SNAPPY)
    monkeypatch.setattr(speedups, "_speedups_install", lambda: True)
    assert _names(moved_formats.LZOP) == ["archivey_speedups"]
    if has_package("archivey_disk_images"):
        assert _names(ArchiveFormat("squashfs")) == ["archivey_speedups"]
    assert _names(moved_formats.SNAPPY) == ["archivey_speedups"]


@requires("archivey_compressors")
def test_the_other_packages_are_reported_where_speedups_cannot_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _absent(monkeypatch, *_LZO_AND_SNAPPY)
    monkeypatch.setattr(speedups, "_speedups_install", lambda: False)
    assert _names(moved_formats.LZOP) == ["compress_utils"]
    assert _names(moved_formats.SNAPPY) == ["compress_utils", "google_crc32c"]
    # They are in no extra, so the hint names each one.
    for component in format_availability(moved_formats.SNAPPY).faster_with:
        assert "archivey[" not in component.install_hint


@requires("archivey_compressors")
def test_speedups_alone_leave_lzo_and_snappy_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    _absent(monkeypatch, *_LZO_AND_SNAPPY[1:])
    assert _names(moved_formats.LZOP) == []
    assert _names(moved_formats.SNAPPY) == []


@requires("archivey_compressors")
def test_speedups_too_old_for_snappy_are_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """0.1.0 decodes LZO and not Snappy; the hint upgrades it."""
    _absent(monkeypatch, *_LZO_AND_SNAPPY)
    package = tmp_path / "archivey_speedups"
    package.mkdir()
    (package / "__init__.py").write_text("raise AssertionError('imported')")
    (package / "lzo1x.py").touch()
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "archivey_speedups", raising=False)
    old = LazyOptional(OptionalLibrary.ARCHIVEY_SPEEDUPS)
    monkeypatch.setattr(deps, "archivey_speedups", old)
    monkeypatch.setattr(speedups, "_speedups_install", lambda: True)
    assert _names(moved_formats.LZOP) == []
    assert _names(moved_formats.SNAPPY) == ["archivey_speedups"]


def test_the_kernels_a_listing_looks_for_need_revision_1() -> None:
    """``speedups_can_decode`` finds a too old archivey-speedups by its missing module, not
    by the kernel's revision, which only an import tells."""
    for kernel in ("lzo1x", "snappy", "crc32c", "ppmd", "brotli"):
        assert MIN_REVISIONS[kernel] == 1, (
            f"an archivey-speedups with an older {kernel} is now skipped, and a "
            "listing does not say so: teach speedups_can_decode"
        )


def test_either_crc32c_package_is_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    """crc32c stands in for google-crc32c."""
    _absent(monkeypatch, *_LZO_AND_SNAPPY[:2], OptionalLibrary.GOOGLE_CRC32C)
    monkeypatch.setitem(
        deps.snappy_libraries,
        OptionalLibrary.COMPRESS_UTILS,
        LazyOptional(OptionalLibrary.COMPRESS_UTILS, present=True),
    )
    monkeypatch.setitem(
        deps.snappy_libraries,
        OptionalLibrary.CRC32C,
        LazyOptional(OptionalLibrary.CRC32C, present=True),
    )
    assert _names(moved_formats.SNAPPY) == []


def test_installed_speedups_leave_it_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    present = LazyOptional(OptionalLibrary.RAPIDGZIP, present=True)
    monkeypatch.setattr(deps, "rapidgzip", present)
    assert _names(ArchiveFormat.GZ) == []


def test_excluded_speedup_carries_the_policy_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        deps, "rapidgzip", LazyOptional(OptionalLibrary.RAPIDGZIP, present=True)
    )
    config = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"rapidgzip"}))
    (component,) = format_availability(ArchiveFormat.GZ, config=config).faster_with
    assert component.name == OptionalLibrary.RAPIDGZIP
    assert component.reason == EXCLUDED_REASON


def test_unreadable_formats_have_no_speedups(monkeypatch: pytest.MonkeyPatch) -> None:
    _absent(monkeypatch, *core_names(OptionalLibrary))
    for fmt in list_known_formats():
        availability = format_availability(fmt)
        if availability.support is FormatSupport.NONE:
            assert availability.faster_with == (), fmt


@requires("archivey_compressors")
def test_snappy_reports_the_package_the_policy_leaves_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With google-crc32c excluded and crc32c absent, installing crc32c is what helps,
    so crc32c is reported, with its install hint and no reason."""
    _absent(monkeypatch, OptionalLibrary.CRC32C)
    for name in (OptionalLibrary.COMPRESS_UTILS, OptionalLibrary.GOOGLE_CRC32C):
        monkeypatch.setitem(
            deps.snappy_libraries, name, LazyOptional(name, present=True)
        )
    config = ArchiveyConfig(
        formats=FormatPolicy(exclude_libraries={"archivey_speedups", "google_crc32c"})
    )
    (found,) = format_availability(moved_formats.SNAPPY, config=config).faster_with
    assert (str(found.name), found.reason) == ("crc32c", "")
    assert found.install_hint == "pip install crc32c"


@requires("archivey_compressors")
def test_snappy_reports_the_policy_when_it_turns_every_package_off() -> None:
    config = ArchiveyConfig(
        formats=FormatPolicy(exclude_libraries={str(name) for name in _LZO_AND_SNAPPY})
    )
    found = format_availability(moved_formats.SNAPPY, config=config).faster_with
    assert [str(m.name) for m in found] == ["archivey_speedups"]
    assert all(m.reason == EXCLUDED_REASON for m in found)


@requires("archivey_compressors")
@pytest.mark.parametrize(
    ("policy", "recommended"),
    [
        (FormatPolicy(), True),
        (FormatPolicy(exclude_libraries={"archivey_speedups"}), False),
        (FormatPolicy(only_libraries={"brotli", "pyppmd"}), False),
    ],
    ids=["default", "excluded", "not-in-only"],
)
def test_ppmd_and_brotli_hints_name_what_the_policy_leaves_on(
    monkeypatch: pytest.MonkeyPatch, policy: FormatPolicy, recommended: bool
) -> None:
    """``[recommended]`` brings archivey-speedups for both, so a call that turns it off
    is told to install the package it can use."""
    _absent(monkeypatch, OptionalLibrary.ARCHIVEY_SPEEDUPS)
    for name in (OptionalLibrary.PYPPMD, OptionalLibrary.BROTLI):
        monkeypatch.setattr(deps, name.value, LazyOptional(name, present=False))
    config = ArchiveyConfig(formats=policy)

    def hint(name: str) -> str:
        return speedups.RECOMMENDED_HINT if recommended else f"pip install {name}"

    (missing,) = format_availability(moved_formats.BROTLI, config=config).missing
    assert (missing.name, missing.install_hint) == ("brotli", hint("brotli"))
    seven_zip = format_availability(ArchiveFormat.SEVEN_Z, config=config).missing
    assert {m.name: m.install_hint for m in seven_zip}["pyppmd"] == hint("pyppmd")
    # The error says the same.
    with pytest.raises(PackageNotInstalledError) as raised:
        open_archive(
            io.BytesIO(b"\x0b\x02\x80hello\x03"),
            format=moved_formats.BROTLI,
            config=config,
        ).read("data")
    assert raised.value.missing[0].install_hint == hint("brotli")
